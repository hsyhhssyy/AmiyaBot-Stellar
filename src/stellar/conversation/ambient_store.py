"""旁听记忆数据结构、窗口缓冲与带合并的异步后台落盘。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from stellar.config import AmbientConfig
from stellar.core.contracts import RequestContext
from stellar.core.logging import get_logger

Action = Literal["silent", "answer", "join"]

_log = get_logger(stage="ambient")
_SAVE_INTERVAL_S = 2.0
_QUOTED_RENDER_CHARS = 80


def _clip(text: str, limit: int = 30) -> str:
    """日志里展示用的短文本。"""
    return (text or "").strip()[:limit]


@dataclass(frozen=True)
class AmbientEntry:
    """一条旁听记录（``ts`` 为单调时钟，只用于话轮与冷却计算）。

    ``is_self=True`` 表示这条是**机器人自己说的**。机器人发言也要入缓冲，否则
    「承接上下文」根本无从谈起：用户回「打过了」时，模型得知道上一条是自己问的
    「我还在想你打不打得过呢」——看不见自己说过什么，就只能接一句无关的话或者装死。
    """

    ts: float
    ctx: RequestContext
    is_self: bool = False
    # 被屏蔽用户的消息只当上下文：留在 transcript 里，但不该成为接话对象
    blocked: bool = False

    @property
    def name(self) -> str:
        """发言人显示名（昵称优先，退化为 user_id）。"""
        return self.ctx.nickname or self.ctx.user_id or "某人"

    def render(self) -> str:
        """渲染成一行 ``昵称：内容``，供拼 transcript 用。

        自己说过的话带「（你）」前缀：群里可能有同名实例，不标出来模型会把自己的
        上一句当成别人说的，然后把同一个观点、同一个笑点再说一遍。

        引用内容内联成「（引用：…）」：旁听 transcript 是单行结构，塞多行标记会散架，
        但完全不写又会让模型看不懂「这」指的是什么。截断到 80 字，别把窗口预算吃光。
        """
        body = self.ctx.text or ("〔图片〕" if self.ctx.has_image else "")
        if self.ctx.has_quoted:
            quoted = self.ctx.quoted_text or f"〔{len(self.ctx.quoted_images)} 张图片〕"
            if len(quoted) > _QUOTED_RENDER_CHARS:
                quoted = quoted[:_QUOTED_RENDER_CHARS].rstrip() + "…"
            body = f"（引用：{quoted}）{body}"
        name = f"{self.name}（你）" if self.is_self else self.name
        return f"{name}：{body}"


@dataclass(frozen=True)
class ParticipationDecision:
    """一次参与判定的结果。

    ``confidence`` 是**最终**置信度（已乘上冷场衰减的意愿系数），``score`` 是原始
    相关性得分——两者分开记，才看得出「是话题不相关」还是「刚说过话要收敛」。
    """

    action: Action
    confidence: float = 0.0
    score: float = 0.0
    reason: str = "empty"
    willingness: float = 1.0
    # 本次判定实际在评的那句话（通常是尾句，也可能被往前挪过几条）。
    # 只给日志用：不加这个字段时，日志里的 tail 会误导排查。
    focus_text: str = ""
    # 连续「回我」到第几句（0 = 这轮不是回我）。链满会退回普通闸门，日志里看得见
    reply_chain: int = 0
    # 本地分已放行，但落在灰区、值得让判官再看一眼（只有判官开启时才可能为 True）
    needs_judge: bool = False
    # 判定过程的完整证据：分项得分、阈值、配额/冷却/参与率快照、判官输出。
    # 只给回复记录用——线上「为什么没接」靠它回答，而不是再翻一遍日志。
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def should_speak(self) -> bool:
        """是否需要发言（``answer`` 与 ``join`` 都算）。"""
        return self.action != "silent"


def _silent(
    score: float = 0.0,
    *,
    reason: str,
    willingness: float = 1.0,
    focus_text: str = "",
    reply_chain: int = 0,
) -> ParticipationDecision:
    """构造一个「不发言」的决定。"""
    return ParticipationDecision(
        action="silent",
        confidence=score * willingness,
        score=score,
        reason=reason,
        willingness=willingness,
        focus_text=focus_text,
        reply_chain=reply_chain,
    )


def _age_label(age_s: float) -> str:
    """行首的相对时间；不到一分钟返回空串。

    短间隔标时间是噪声，超过一分钟才说明「这已经翻篇了」——模型看不出
    三十行流水账里哪几行是十分钟前的，就只能挑最显眼的那件事接。
    """
    minutes = int(max(0.0, age_s) // 60)
    if minutes < 1:
        return ""
    if minutes < 60:
        return f"{minutes}分钟前"
    return f"{minutes // 60}小时前"


def format_transcript(
    entries: Sequence[AmbientEntry], *, max_chars: int = 1500, now: float | None = None
) -> str:
    """把旁听窗口拼成「昵称：内容」的多行文本（超出预算时从最旧的开始丢）。

    ``now`` 非空时给老于一分钟的行加「（N分钟前）」前缀，只给需要看时距的调用方用：
    接话提示词要它，群聊背景块与判官不需要——那两处加前缀只是白花字数。
    """
    budget = max(200, int(max_chars))
    kept: list[str] = []
    total = 0
    for entry in reversed(list(entries)):
        line = entry.render()
        if now is not None:
            label = _age_label(now - entry.ts)
            if label:
                line = f"（{label}）{line}"
        if total + len(line) + 1 > budget:
            break
        kept.append(line)
        total += len(line) + 1
    return "\n".join(reversed(kept))


def _safe_name(group_id: str) -> str:
    """把群 id 变成安全文件名（保留可读前缀 + 短哈希防碰撞）。"""
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", group_id)[:40]
    digest = hashlib.sha1(group_id.encode()).hexdigest()[:8]
    return f"{slug}-{digest}" if slug else digest


class AmbientStore:
    """旁听窗口落盘：每群一个 JSON，原子写，任何 OSError 都降级为「没存上」。

    存的是**原始群消息**（旁听本来就是别人的话），是隐私面最大的一档，
    所以只保留 ``context_window_s`` 以内的条目——重启后恢复几小时前的对话，
    只会让模型拿旧话题接话。

    文件里记的是 ``ago_s``（保存时距该消息多少秒）而不是绝对时间：
    单调时钟跨进程不可比，墙上时间又要处理机器时间跳变。
    """

    def __init__(self, directory: str | Path) -> None:
        self._dir = Path(directory)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: OrderedDict[str, tuple[list[AmbientEntry], float, int]] = OrderedDict()
        self._inflight = False
        self._closed = False
        self._writer: threading.Thread | None = None

    def _ensure_writer_locked(self) -> None:
        if self._writer is None and not self._closed:
            self._writer = threading.Thread(target=self._write_loop, name="stellar-ambient", daemon=True)
            self._writer.start()

    def _write_loop(self) -> None:
        while True:
            with self._lock:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if self._closed and not self._pending:
                    self._cond.notify_all()
                    return
                group_id, (entries, now, observed_count) = self._pending.popitem(last=False)
                self._inflight = True
            try:
                self.save(group_id, entries, now, observed_count=observed_count)
            finally:
                with self._lock:
                    self._inflight = False
                    if not self._pending:
                        self._cond.notify_all()

    def save_async(
        self,
        group_id: str,
        entries: Sequence[AmbientEntry],
        now: float,
        *,
        observed_count: int = 0,
    ) -> None:
        """把同群最新窗口投递到后台合并落盘线程，不阻塞事件循环。"""
        with self._lock:
            if self._closed:
                closed_copy = list(entries)
            else:
                self._pending[group_id] = (list(entries), now, max(0, int(observed_count)))
                self._pending.move_to_end(group_id)
                self._ensure_writer_locked()
                self._cond.notify_all()
                return
        self.save(group_id, closed_copy, now, observed_count=observed_count)

    def flush(self) -> None:
        """等待后台队列中尚未落盘的旁听窗口全部写完。"""
        with self._lock:
            while self._pending or self._inflight:
                self._cond.wait()

    def close(self) -> None:
        """冲刷队列并停止后台落盘线程。"""
        with self._lock:
            self._closed = True
            writer = self._writer
            self._writer = None
            self._cond.notify_all()
        if writer is not None:
            writer.join(timeout=2.0)

    def path(self, group_id: str) -> Path:
        """该群的文件路径。"""
        return self._dir / f"{_safe_name(group_id)}.json"

    def load(self, group_id: str, *, max_age_s: float) -> list[AmbientEntry]:
        """读回 ``max_age_s`` 以内的条目（旧→新）；不存在或读坏都返回空列表。"""
        entries, _ = self.load_state(group_id, max_age_s=max_age_s)
        return entries

    def load_state(self, group_id: str, *, max_age_s: float) -> tuple[list[AmbientEntry], int]:
        """读回窗口条目与累计观察条数；不存在或读坏返回 ``([], 0)``。"""
        self.flush()
        try:
            raw = json.loads(self.path(group_id).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return [], 0
        if not isinstance(raw, dict):
            return [], 0

        items = raw.get("entries")
        if not isinstance(items, list):
            return [], 0

        raw_count = raw.get("observed_count")
        observed_count = (
            max(0, int(raw_count))
            if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool)
            else len(items)
        )

        saved_at = raw.get("saved_at")
        # 保存时刻距现在过了多久：盘上的相对时间要整体往后平移这一段
        since_save = time.time() - float(saved_at) if isinstance(saved_at, (int, float)) else 0.0
        since_save = max(0.0, since_save)

        entries: list[AmbientEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            ago = item.get("ago_s")
            age = (float(ago) if isinstance(ago, (int, float)) else 0.0) + since_save
            if age > max_age_s:
                continue
            image_urls = [str(url) for url in item.get("image_urls") or [] if url]
            entries.append(
                AmbientEntry(
                    ts=time.monotonic() - age,
                    ctx=RequestContext(
                        text=text,
                        user_id=str(item.get("user_id") or ""),
                        nickname=str(item.get("nickname") or ""),
                        channel="group",
                        channel_id=group_id,
                        origin="ambient",
                        has_image=bool(image_urls),
                        image_urls=image_urls,
                        at_target=[str(name) for name in item.get("at_target") or [] if name],
                    ),
                    is_self=bool(item.get("is_self")),
                )
            )
        return entries, observed_count

    def save(
        self,
        group_id: str,
        entries: Sequence[AmbientEntry],
        now: float,
        *,
        observed_count: int = 0,
    ) -> bool:
        """原子写入；``now`` 是调用方的单调时钟，用来算每条消息的 ``ago_s``。"""
        path = self.path(group_id)
        tmp = path.with_name(f"{path.name}.tmp")
        payload = {
            "group_id": group_id,
            "saved_at": time.time(),
            "observed_count": max(0, int(observed_count)),
            "entries": [
                {
                    "ago_s": max(0.0, now - item.ts),
                    "is_self": item.is_self,
                    "text": item.ctx.text,
                    "user_id": item.ctx.user_id,
                    "nickname": item.ctx.nickname,
                    "image_urls": list(item.ctx.image_urls),
                    "at_target": list(item.ctx.at_target),
                }
                for item in entries
            ],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
            return True
        except OSError as exc:
            _log.debug(f"ambient save failed group={group_id} err={type(exc).__name__}: {exc}")
            try:
                tmp.unlink()
            except OSError:
                pass
            return False

    def delete(self, group_id: str) -> bool:
        """删除该群的文件；存在并被删掉返回 True。"""
        with self._lock:
            self._pending.pop(group_id, None)
        self.flush()
        try:
            self.path(group_id).unlink()
            return True
        except OSError:
            return False


class AmbientBuffer:
    """每群一个环形缓冲（可选落盘，见 ``ambient.persist``）。

    只保留最近 ``window_size`` 条：旁听的目的不是存档，是让机器人知道
    「刚才大家在聊什么」，超出的部分没有价值，留着只会放大隐私面。
    落盘时也只恢复 ``context_window_s`` 以内的条目，重启后不会拿旧话题接话。
    """

    def __init__(
        self,
        cfg: AmbientConfig,
        clock: Callable[[], float] = time.monotonic,
        store: AmbientStore | None = None,
    ) -> None:
        self._cfg = cfg
        self._clock = clock
        self._groups: OrderedDict[str, deque[AmbientEntry]] = OrderedDict()
        self._pushed = 0
        # None = 纯内存（``ambient.persist=false``），重启后从头听
        self._store = store
        self._loaded: set[str] = set()
        self._observed_counts: dict[str, int] = {}
        self._last_save: dict[str, float] = {}

    # ---------- 写 ----------

    def push(
        self,
        group_id: str,
        ctx: RequestContext,
        *,
        is_self: bool = False,
        blocked: bool = False,
    ) -> int:
        """写入一条消息（用户或机器人自己），返回该群当前缓冲条数。"""
        if not group_id:
            return 0
        self._ensure_loaded(group_id)

        bucket = self._groups.get(group_id)
        if bucket is None:
            bucket = deque(maxlen=max(2, int(self._cfg.window_size)))
            self._groups[group_id] = bucket

        bucket.append(AmbientEntry(ts=self._clock(), ctx=ctx, is_self=is_self, blocked=blocked))
        self._groups.move_to_end(group_id)
        self._pushed += 1
        if not is_self:
            self._observed_counts[group_id] = self._observed_counts.get(group_id, 0) + 1
        self._enforce_group_limit()
        self._save(group_id)
        return len(bucket)

    def push_self(self, group_id: str, text: str, *, name: str = "阿米娅", max_chars: int = 200) -> int:
        """把机器人自己说的话也记进缓冲（让后续「回我」判定和 transcript 都能看见）。

        默认截到 200 字：一段完整回答可能上千字，原样塞进去会把整个 transcript
        的预算吃光，反而让模型看不到别人的话。
        """
        body = (text or "").strip()
        if not body:
            return 0
        if len(body) > max_chars:
            body = body[: max(1, max_chars - 1)] + "…"
        ctx = RequestContext(
            text=body,
            user_id="__self__",
            nickname=name,
            channel="group",
            channel_id=group_id,
        )
        return self.push(group_id, ctx, is_self=True)

    def clear(self, group_id: str) -> bool:
        """清空某个群的缓冲；存在则返回 True。"""
        existed = self._groups.pop(group_id, None) is not None
        self._observed_counts.pop(group_id, None)
        self._loaded.add(group_id)
        if self._store is not None:
            self._store.delete(group_id)
        return existed

    def observed_count(self, group_id: str) -> int:
        """该群累计旁听到的群友消息数（不含机器人自己；可选持久化）。"""
        if not group_id:
            return 0
        self._ensure_loaded(group_id)
        return self._observed_counts.get(group_id, 0)

    # ---------- 读 ----------

    def recent(self, group_id: str, limit: int | None = None) -> list[AmbientEntry]:
        """返回最近 ``limit`` 条（默认整个窗口），按时间从旧到新。"""
        self._ensure_loaded(group_id)
        bucket = self._groups.get(group_id)
        if not bucket:
            return []
        items = list(bucket)
        if limit is not None and limit > 0:
            items = items[-limit:]
        return items

    def recent_within(
        self,
        group_id: str,
        *,
        window_s: float,
        now: float | None = None,
    ) -> list[AmbientEntry]:
        """返回最近 ``window_s`` 秒内的条目（旧→新）。

        给「被点名时补上下文」用：几小时前的话题放进提示词是噪声，
        「省流一下」要的是刚才那几分钟。整窗返回会把 token 花在已经不相关的内容上。
        """
        self._ensure_loaded(group_id)
        bucket = self._groups.get(group_id)
        if not bucket:
            return []
        current = self._clock() if now is None else now
        horizon = current - max(1.0, float(window_s))
        return [item for item in bucket if item.ts >= horizon]

    def recent_images(self, group_id: str, *, limit: int, window: int = 12) -> list[str]:
        """取最近 ``window`` 条消息里的图片 URL（旧→新），最多 ``limit`` 张。

        为什么只取末尾 ``limit`` 张：群里连发十几张截图时，全给模型既吃预算，
        也对不上「大家在聊最后那几张」的事实。机器人自己说的话不算——它没发过图。
        """
        if limit <= 0:
            return []
        entries = self.recent(group_id)[-max(1, int(window)):]
        urls: list[str] = []
        for entry in entries:
            if entry.is_self:
                continue
            urls.extend(url for url in entry.ctx.image_urls if url)
        return urls[-limit:]

    def recent_self(
        self,
        group_id: str,
        *,
        window_s: float = 1800.0,
        now: float | None = None,
    ) -> list[str]:
        """返回机器人自己最近 ``window_s`` 秒内说过的话（旧→新）。

        用来挡「同一句话换个开头再说一遍」：transcript 里能看见自己的发言，
        但模型仍会复读自己的观点与笑点，落一道确定性的闸比只靠提示词稳。
        """
        return [
            (item.ctx.text or "").strip()
            for item in self.recent_within(group_id, window_s=window_s, now=now)
            if item.is_self and (item.ctx.text or "").strip()
        ]

    def groups(self) -> list[str]:
        """当前有缓冲的群（按最近活跃排序）。"""
        return list(self._groups.keys())

    def last_activity_at(self, group_id: str) -> float | None:
        """该群最后一条消息的时间（调试/测试用）。"""
        bucket = self._groups.get(group_id)
        return bucket[-1].ts if bucket else None

    @property
    def total_pushed(self) -> int:
        """累计旁听条数（观测用）。"""
        return self._pushed

    # ---------- 内部 ----------

    def _enforce_group_limit(self) -> None:
        """群数量超过上限时淘汰最久未活跃的（旁听不能无界占内存）。"""
        limit = max(1, int(self._cfg.max_groups))
        while len(self._groups) > limit:
            self._groups.popitem(last=False)

    def _ensure_loaded(self, group_id: str) -> None:
        """重启后第一次碰到这个群时才读盘，且只认 ``context_window_s`` 以内的条目。"""
        if self._store is None or group_id in self._loaded:
            return
        self._loaded.add(group_id)
        entries, observed = self._store.load_state(
            group_id, max_age_s=float(self._cfg.context_window_s)
        )
        self._observed_counts[group_id] = max(self._observed_counts.get(group_id, 0), observed)
        if group_id in self._groups or not entries:
            return
        self._groups[group_id] = deque(entries, maxlen=max(2, int(self._cfg.window_size)))

    def _save(self, group_id: str) -> None:
        """落盘（``persist=false`` 时什么都不做）。

        同群 2 秒内只写一次：旁听是「刚才聊了什么」，丢两秒的增量没有价值，
        而每条群消息都落盘会让 IO 跟着聊天频率走。
        """
        if self._store is None:
            return
        now = self._clock()
        last = self._last_save.get(group_id)
        # 第一次必须写；之后同群 2 秒内只写一次
        if last is not None and now - last < _SAVE_INTERVAL_S:
            return
        self._last_save[group_id] = now
        bucket = self._groups.get(group_id)
        if bucket is None:
            return
        observed = self._observed_counts.get(group_id, 0)
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if in_loop:
            self._store.save_async(group_id, list(bucket), now, observed_count=observed)
        else:
            self._store.save(group_id, list(bucket), now, observed_count=observed)

    def flush(self) -> None:
        """冲刷旁听落盘队列。"""
        if self._store is not None:
            self._store.flush()

    def close(self) -> None:
        """停用并关闭旁听存储线程。"""
        if self._store is not None:
            self._store.close()


