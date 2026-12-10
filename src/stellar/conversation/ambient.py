"""群聊旁听与参与决策（感知层 + 决策层）。

行为约定：

1. 全量群消息先进 :class:`AmbientBuffer`（内存缓冲、零 LLM，可选落盘），**不直接进 Agent**；
2. 参与判定以「话轮」为单位：:class:`AmbientWatcher` 用 debounce 等群里静默
   ``quiet_gap_s`` 才评估一次。逐条判断既烧钱，又会在别人话没说完时抢话；
3. 判定结果是结构化的 :class:`ParticipationDecision`（action / confidence / reason），
   ``reason`` 不是给模型看的，是给调参用的：按 reason 统计「发言后被接话率」，
   阈值才有依据收紧或放开；
4. 默认 ``observe_only=True``：判定通过也只写一条 ``would_join`` 日志，不发言。

这一层不 import 任何框架代码，也不发起网络请求，因此可以完全离线测试。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from datetime import time as dt_time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from stellar.config import AmbientConfig
from stellar.conversation.trigger import looks_like_summon
from stellar.core.contracts import RequestContext
from stellar.core.logging import get_logger

if TYPE_CHECKING:
    # 只用于类型：判官实现反过来要 import 本模块的 AmbientEntry，
    # 放在运行时 import 会成环。
    from stellar.conversation.control import GroupControl
    from stellar.conversation.judge import Judge

Action = Literal["silent", "answer", "join"]

_log = get_logger(stage="ambient")

# 旁听落盘的节流间隔（秒）：同群 2 秒内只写一次，丢这点增量对「刚才聊了什么」没有影响
_SAVE_INTERVAL_S = 2.0

# 问句特征：拆出「为什么/为啥」信号，其余词表与标点保持不变
_WHY_MARKS = ("为什么", "为啥")
_OTHER_LEXICAL_QUESTION_MARKS = ("吗", "呢", "多少", "什么", "怎么", "哪个", "求")
_PUNCT_QUESTION_MARKS = ("?", "？")
_QUESTION_MARKS = (*_PUNCT_QUESTION_MARKS, *_OTHER_LEXICAL_QUESTION_MARKS, *_WHY_MARKS)
# 领域词：**加分项，不是门槛**。能给出知识库里有、别人给不出的东西时更容易被选中，
# 但「不是游戏话题」不再等于「不该开口」——群里大半时间聊的本来就不是游戏。
_DOMAIN_WORDS = (
    "干员",
    "材料",
    "掉落",
    "关卡",
    "模组",
    "技能",
    "专精",
    "精英",
    "精一",
    "精二",
    "招募",
    "基建",
    "作战",
    "敌人",
    "皮肤",
    "词条",
    "集成战略",
    "肉鸽",
    "复刻",
    "信物",
    "芯片",
    "龙门币",
    "理智",
    "公开招募",
)
# 参与权重：判的是「这一刻有没有可接的东西」，不是「话题对不对」。
_BASE_BONUS = 0.10  # 有人在说话本身就值得听，不要求话题是游戏
_QUESTION_BONUS = 0.30  # 有人在问 → 最容易接
_DOMAIN_BONUS = 0.15  # 能给出别人给不出的东西，更容易接
_IMAGE_BONUS = 0.20  # 带图 = 有具体的东西可以评论（群里大半消息是图）
_ENTITY_BONUS = 0.10  # 提到关卡号（H12-4）这类具体实体
_LONG_BONUS = 0.10  # 有信息量的一整句
_SHORT_PENALTY = -0.25  # 「嗯」「草」「好」这种接不了
_AT_OTHER_PENALTY = -0.40  # @ 了别人 → 大概率在找人，插进去是抢话
# @ 了别人时不能一刀切：群里常见「@A 阿米娅刚才说的对吗」——表面在找 A，
# 实际在说机器人。两个降档信号（见 score_join）：
_AT_OTHER_NAME_RATIO = 0.25  # 这句里点了机器人的名字 → 几乎不压
_AT_OTHER_SELF_RATIO = 0.5  # 机器人刚在这个话头里开过口 → 减半
_AT_OTHER_SELF_WINDOW_S = 300.0  # 「刚开过口」按这个窗口算（5 分钟）
_BARE_QUESTION_PENALTY = -0.50  # 单发一个问号，没有内容可接

# 多人接力：末段几条里出现多个不同的人快速互相接话，说明群里正在
# 「几个人对着聊」，这时插进去打断感最强。
_MULTI_PARTY_WINDOW = 6
_MULTI_PARTY_SPEAKERS = 3
# 游戏内实体样式：H12-4 / 3-8 / S3-1 / 12-4
_ENTITY_RE = re.compile(r"[A-Za-z]{0,2}\d{1,2}-\d{1,2}")

# 承接式开场：这类短句单看没有信息量，必须结合上文才知道在问什么
# （「还差多少个」「那精二呢」「所以呢」）。
_FOLLOWUP_PREFIXES = ("那", "这", "它", "他", "她", "还", "所以", "然后", "如果", "要是", "还有")
_FOLLOWUP_MAX_CHARS = 20

# 上下文加分：只看最近几条，且**只加分不减分**——
# 前文能说明「更该接」，说明不了「不该接」；该压制的场景（@ 了别人、纯语气词）
# 已经在单条规则里扣过分了。
_CONTEXT_WINDOW = 5
_CONTEXT_BONUS = 0.12  # 前文在聊游戏内容，这句也沾边
_CONTEXT_FOLLOWUP_BONUS = 0.30  # 前文在聊 + 这句是承接式追问

_MAX_JOIN_SCORE = 0.95

# 「这一轮真正在说的是哪句」的扫描参数：群里常见「一句正经话 + 一串表情」，
# 只给最后一条打分会被单个表情盖掉前一句。
_FILLER_MAX_CHARS = 3  # 无图且去空白后 ≤ 3 字，视为填充（表情、拟声、单字回应）
_SCAN_LOOKBACK = 5  # 最多往前找几条
_SCAN_WINDOW_S = 30.0  # 超过这么久的不再当作「这轮在聊的事」
# 同一个人连着发的几条，间隔小于这个就算「一段话」。
# 真人是一句话拆成好几条发的（「那个」/「银灰精二」/「需要什么」/「材料啊」），
# 逐条打分每一片都不像话——必须合成一段再评。
_MERGE_GAP_S = 15.0
_MERGE_MAX_MSGS = 6  # 一段最多并几条，防止刷屏把一段撑爆
# 接话的硬上限在预算之外再留一点余量：给下层自己收尾的机会，超了就放弃这个话轮
_JOIN_HARD_GRACE_S = 5.0
# 骰子底数：过了阈值就大概率接，只有低分候选才会被随机挡掉
_DICE_FLOOR = 0.6
# 日配额窗口：24 小时（秒）
_DAY_S = 86400.0

# 引用内容在 transcript 里的展示上限：它是旁白，不该挤占别人的发言
_QUOTED_RENDER_CHARS = 80


def _clip(text: str, limit: int = 30) -> str:
    """日志里展示用的短文本。"""
    return (text or "").strip()[:limit]


def _to_time(text: str) -> dt_time:
    """把 ``HH:MM`` 解析成时刻；格式不对抛 ``ValueError``。"""
    hour, _, minute = text.strip().partition(":")
    return dt_time(int(hour), int(minute))


def _parse_quiet_span(raw: str) -> tuple[dt_time, dt_time] | None:
    """解析 ``"HH:MM-HH:MM"``；不认识就返回 ``None``。

    配置层已经校验过格式（``AmbientConfig._check_quiet_hours``），
    这里的 ``None`` 只是防御：手改内存里的配置也不该把整轮判定打挂。
    """
    start, sep, end = str(raw).partition("-")
    if not sep:
        return None
    try:
        return _to_time(start), _to_time(end)
    except ValueError:
        return None


# QQ 的表情/贴纸/图片在正文里是标记，不是字：`<faceType=6,faceId="0",ext="...">`、
# `[image]`。按原样算长度，一条纯表情会被当成长文本而加分。
_MARKUP_RE = re.compile(r"<[^<>]{1,200}>|【图片】|\[image\]|\[图片\]|\[表情\]")


def _content_text(text: str) -> str:
    """去掉表情/图片标记后的正文，仅用于判定。"""
    return _MARKUP_RE.sub(" ", text or "").strip()


def _is_filler(entry: AmbientEntry) -> bool:
    """是不是没法当作「接哪句」锚点的填充消息。

    表情、拟声词、单字回应都属于这一类：它们本身接不了，但**不能因为它们
    排在最后就把前一句也一起丢掉**。
    """
    if entry.ctx.has_image:
        return False
    return len(_content_text(entry.ctx.text)) <= _FILLER_MAX_CHARS


def _is_emoji_only(entry: AmbientEntry) -> bool:
    """纯表情/符号，一个字都没有。

    比 :func:`_is_filler` 严格：「打过了」也是三个字，但它是一句正经回应，
    不能被当成填充跳过——否则「A 先接、B 再接」会被误判成两个人都在回机器人。
    """
    if entry.ctx.has_image:
        return False
    text = _content_text(entry.ctx.text)
    return bool(text) and not any(char.isalnum() for char in text)


def _is_followup(text: str) -> bool:
    """是不是「接着上文问」的短句。

    「还差多少个」独立看毫无线索；前一句是「银灰精二要 4 个近卫双芯片」时，
    它就是一句明确的追问——这种话不接，群里会觉得机器人聋了。

    两个条件缺一不可：**承接式开头** + **疑问特征**。
    少了后者，「这个干员真强」这种陈述会被误判成追问然后插嘴。
    """
    stripped = (text or "").strip()
    if not stripped or len(stripped) > _FOLLOWUP_MAX_CHARS:
        return False
    if not stripped.startswith(_FOLLOWUP_PREFIXES):
        return False
    return any(mark in stripped for mark in _QUESTION_MARKS)


def _has_domain(entry: AmbientEntry) -> bool:
    """这条消息有没有提到游戏内容（用来判断「前面在聊什么」）。"""
    lowered = (entry.ctx.text or "").lower()
    return any(word in lowered for word in _DOMAIN_WORDS)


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

    def path(self, group_id: str) -> Path:
        """该群的文件路径。"""
        return self._dir / f"{_safe_name(group_id)}.json"

    def load(self, group_id: str, *, max_age_s: float) -> list[AmbientEntry]:
        """读回 ``max_age_s`` 以内的条目（旧→新）；不存在或读坏都返回空列表。"""
        entries, _ = self.load_state(group_id, max_age_s=max_age_s)
        return entries

    def load_state(self, group_id: str, *, max_age_s: float) -> tuple[list[AmbientEntry], int]:
        """读回窗口条目与累计观察条数；不存在或读坏返回 ``([], 0)``。"""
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
        if bucket is not None:
            self._store.save(
                group_id,
                list(bucket),
                now,
                observed_count=self._observed_counts.get(group_id, 0),
            )


class _GroupState:
    """单个群的参与状态：上次发言、意愿、配额窗口。"""

    __slots__ = (
        "last_spoke_at",
        "willingness",
        "cold_settled",
        "speak_log",
        "day_log",
        "reply_chain",
        "seen_log",
        "spoken_images",
    )

    def __init__(self) -> None:
        self.last_spoke_at: float | None = None
        self.willingness: float = 1.0
        self.cold_settled: bool = True
        self.speak_log: deque[float] = deque()
        # 日配额的窗口（24h）。speak_log 只留一小时，统计不出「今天说了多少」，
        # 所以单独记一份；一天最多几十条，内存可忽略。
        self.day_log: deque[float] = deque()
        # 连续「回我」的次数：活跃群里不封顶就会变成乒乓
        self.reply_chain: int = 0
        # 群消息时间戳（参与率闸的分母）。只存时间，不存内容
        self.seen_log: deque[float] = deque(maxlen=2000)
        # 已经评论过的图 URL：同一张图会在缓冲里待好几条，不记就每个话轮都评一次。
        # 只存最近 64 个 URL（图不常换），不存图片本身。
        self.spoken_images: deque[str] = deque(maxlen=64)


class ParticipationGate:
    """判断「这一轮该不该开口」。

    全部是本地启发式 + 闸门，**不调用 LLM**：判定本身不该比回答更贵。
    所有时间从注入的 ``clock`` 取，因此在测试里可以把冷却/衰减一秒不睡地跑完。

    不对称阈值是这个类的核心：被叫到名字（``addressed_confidence``）门槛低，
    主动插话（``join_confidence``）门槛高——因为插话的社交成本更高。
    """

    def __init__(
        self,
        cfg: AmbientConfig,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        wall_clock: Callable[[], datetime] = datetime.now,
        cfg_of: Callable[[str], AmbientConfig] | None = None,
        join_scores_of: Callable[[str], Mapping[str, float]] | None = None,
    ) -> None:
        self._cfg = cfg
        # 分群覆盖：同一个闸门服务所有群，判定前按群解析一次。默认没有解析器，
        # 所有群共用传入的那份配置（测试与单群场景不必关心分群）。
        self._cfg_of = cfg_of
        self._join_scores_of = join_scores_of
        self._clock = clock
        self._rng = rng
        # 免打扰时段要的是「墙上时间」，与冷却用的单调时钟不是一回事：
        # monotonic 只在进程内可比，算不出「现在几点」。
        self._wall_clock = wall_clock
        self._states: dict[str, _GroupState] = {}

    # ---------- 判定 ----------

    def _cfg_for(self, group_id: str) -> AmbientConfig:
        """该群生效的接话参数；解析器出错就退回全局值，判定不能因配置读失败而停摆。"""
        if self._cfg_of is None:
            return self._cfg
        try:
            return self._cfg_of(group_id)
        except Exception:  # 覆盖文件损坏、并发写盘等，一律按全局配置继续
            return self._cfg

    def evaluate(
        self,
        group_id: str,
        messages: Sequence[AmbientEntry],
        *,
        now: float | None = None,
    ) -> ParticipationDecision:
        """评估当前话轮；返回结构化决定（``silent`` 表示这次不接）。"""
        current = self._clock() if now is None else now
        if not messages:
            return _silent(reason="empty")
        cfg = self._cfg_for(group_id)

        state = self._state(group_id)
        self._settle_cold(state, messages, current, cfg)

        picked, miss = self._pick_candidate(messages, current)
        if picked is None:
            return _silent(reason=miss)

        # 注意：下面评的是 ``focus``——那个人**整段话合起来**之后的样子，
        # 不是 ``messages[-1]``，也不是单条片段。尾部可能是别人跟的表情，
        # 而一段话常被拆成好几条发——见 _pick_candidate / _merge 的注释。
        start, end = picked
        focus = self._merge(messages[start : end + 1])
        focus_text = _clip(focus.ctx.text)
        chain = state.reply_chain

        if focus.blocked:
            # 屏蔽用户：消息进上下文是为了别接断，但它不能成为「该回应的人」
            return _silent(reason="blocked_user")

        if self._looks_addressed(focus, cfg):
            # 被点名不吃冷却/配额/比例：人家在问你，装没听见才不正常。
            # 回复链在 note_spoken 里随 reason="addressed" 归零（这是新一段对话）
            return ParticipationDecision(
                action="answer",
                confidence=1.0,
                score=1.0,
                reason="addressed",
                willingness=state.willingness,
                focus_text=focus_text,
            )

        # 同一张图只评论一次：图的分数恒定（_IMAGE_BONUS），不拦就会每个话轮都调一次模型。
        # 被点名（addressed）已在上面 return，所以「阿米娅这图是什么」照常能答。
        #
        # 分数先算：被配额/参与率/冷却挡下的话轮也要带着分数进记录，否则调参时分不清
        # 挡掉的是高分问题还是低分闲聊。计算是纯正则；顺序仍是被点名优先、频率闸其次。
        learned_scores = self._learned_scores_for(group_id)
        breakdown: dict[str, float] = {}
        score, score_reason = self.score_join(
            focus,
            messages[:start],
            details=breakdown,
            cfg=cfg,
            learned_scores=learned_scores,
        )
        _, question_source = self._resolve_question_bonus(focus.ctx.text or "", cfg, learned_scores)
        effective = score * state.willingness
        # 阈值分两档：提到名字（但不像在叫它）时门槛放低一点，
        # 纯旁观时门槛最高——插话是加进去的，不是被要求的。
        mentioned = self._name_mentioned(focus, cfg)
        threshold = cfg.addressed_confidence if mentioned else cfg.join_confidence
        detail: dict[str, Any] = {
            "window": len(messages),
            "focus_index": [start, end],
            "focus_merged": end - start + 1,
            "focus_text": focus_text,
            "focus_chars": len(focus.ctx.text or ""),
            "focus_images": len(focus.ctx.image_urls),
            "score": round(score, 3),
            "score_reason": score_reason,
            "breakdown": breakdown,
            "willingness": round(state.willingness, 3),
            "effective": round(effective, 3),
            "threshold": float(threshold),
            "threshold_kind": "addressed" if mentioned else "join",
            "reply_chain": chain,
            "last_spoke_ago_s": (
                None if state.last_spoke_at is None else round(current - state.last_spoke_at, 1)
            ),
            "cooldown_s": float(cfg.cooldown_s),
            "spoke_hour": len(state.speak_log),
            "spoke_day": len(state.day_log),
            "quota_hour": int(cfg.quota_per_hour),
            "quota_day": int(cfg.quota_per_day),
            "quiet_hours": self._in_quiet_hours(cfg),
            "share_blocked": self._share_blocked(state, current, cfg),
            "multi_party": self._multi_party_blocked(messages, cfg),
            "judge_worthy": self._judge_worthy(effective, cfg),
        }

        if question_source:
            detail["question_source"] = question_source

        def with_detail(decision: ParticipationDecision) -> ParticipationDecision:
            """把这份判定明细挂上去：沉默的回合靠它说明「为什么憋住」。"""
            return replace(decision, detail=dict(detail))

        if focus.ctx.has_image and any(
            url and url in state.spoken_images for url in focus.ctx.image_urls
        ):
            return with_detail(
                _silent(
                    score,
                    reason="image_seen",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        # 配额与参与率是所有主动开口的公共闸，必须排在「回我」之前：该分支会直接 return，
        # 排在它后面等于对最频繁的通路失效。被点名（addressed）已在上面豁免。
        if not self._quota_ok(state, current, cfg):
            return with_detail(
                _silent(
                    score,
                    reason="quota",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )
        # 日配额是小时配额的兜底：一小时 4 条本身没错，但摊到一整天仍然太多。
        if not self._day_quota_ok(state, current, cfg):
            return with_detail(
                _silent(
                    score,
                    reason="quota_day",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )
        # 免打扰时段只拦主动开口：半夜有人 @ 问正事，装死比出声更糟。
        if self._in_quiet_hours(cfg):
            return with_detail(
                _silent(
                    score,
                    reason="quiet_hours",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )
        if self._share_blocked(state, current, cfg):
            # 参与率超了：群里已经热闹到「它再说一句就成了主角」。
            # 只有这道闸会随着群活跃度自动变严，其余都是固定值。
            return with_detail(
                _silent(
                    score,
                    reason="share",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        if self._is_reply_to_me(messages, start, cfg):
            # 「回我」不封顶就是活跃群里的乒乓：机器人一说完，下一个说话的人必然
            # 紧跟其后，于是每一句都判成「在回我」。三层限制：
            #   1. 连续接 max_reply_chain 句后**退回普通闸门**；
            #   2. 再自然也要隔 reply_min_gap_s；
            #   3. 上面的配额与参与率同样管它。
            chain_full = chain >= max(1, int(cfg.max_reply_chain))
            gap_blocked = (
                state.last_spoke_at is not None
                and current - state.last_spoke_at < float(cfg.reply_min_gap_s)
            )
            if not chain_full and not gap_blocked:
                detail["forced"] = "reply_to_me"
                return with_detail(
                    ParticipationDecision(
                        action="answer",
                        confidence=1.0,
                        score=1.0,
                        reason="reply_to_me",
                        willingness=state.willingness,
                        focus_text=focus_text,
                        reply_chain=chain + 1,
                    )
                )
            if gap_blocked and not chain_full:
                return with_detail(
                    _silent(
                        score,
                        reason="reply_gap",
                        willingness=state.willingness,
                        focus_text=focus_text,
                        reply_chain=chain,
                    )
                )
            # 链满：不直接答，落到下面的普通闸门——真想接就还得过阈值与冷却

        # 几个人正在快速互相接话时插进去，打断感最强。排在「回我」之后：
        # 明确在回机器人的那句不算打断。默认关闭，见 suppress_multi_party。
        if self._multi_party_blocked(messages, cfg):
            return with_detail(
                _silent(
                    score,
                    reason="multi_party",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        if effective < threshold:
            return with_detail(
                _silent(
                    score,
                    reason=f"low_confidence:{score_reason}",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        if state.last_spoke_at is not None and current - state.last_spoke_at < cfg.cooldown_s:
            return with_detail(
                _silent(
                    score,
                    reason="cooldown",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        # 概率门：只给「刚过线」的候选留一点随机，不按分数等比拒绝。
        # 真正的节流交给冷却与配额，那两条可控。
        if self._rng() > min(1.0, _DICE_FLOOR + effective):
            return with_detail(
                _silent(
                    score,
                    reason="dice",
                    willingness=state.willingness,
                    focus_text=focus_text,
                    reply_chain=chain,
                )
            )

        return with_detail(
            ParticipationDecision(
                action="join",
                confidence=effective,
                score=score,
                reason=score_reason,
                willingness=state.willingness,
                focus_text=focus_text,
                reply_chain=chain,
                needs_judge=self._judge_worthy(effective, cfg),
            )
        )

    def _learned_scores_for(self, group_id: str) -> Mapping[str, float] | None:
        if self._join_scores_of is None or not group_id:
            return None
        try:
            return self._join_scores_of(group_id)
        except Exception:
            return None

    @staticmethod
    def _resolve_question_bonus(
        text: str,
        cfg: AmbientConfig,
        learned_scores: Mapping[str, float] | None = None,
    ) -> tuple[float, str]:
        """按词类优先级与每群学习/覆盖值计算问句加分，返回 ``(bonus, source)``。"""
        has_why = any(mark in text for mark in _WHY_MARKS)
        has_other = any(mark in text for mark in _OTHER_LEXICAL_QUESTION_MARKS)
        has_punct = any(mark in text for mark in _PUNCT_QUESTION_MARKS)
        if not (has_why or has_other or has_punct):
            return 0.0, ""

        overrides = cfg.join_score_overrides or {}
        if "why_question" in overrides:
            why_bonus = float(overrides["why_question"])
            why_source = "override:why_question"
        elif learned_scores is not None and "why_question" in learned_scores:
            why_bonus = float(learned_scores["why_question"])
            why_source = "learned:why_question"
        else:
            why_bonus = _QUESTION_BONUS
            why_source = "default"

        if has_other:
            if has_why and why_bonus > _QUESTION_BONUS:
                raw_bonus, source = why_bonus, why_source
            else:
                raw_bonus, source = _QUESTION_BONUS, "default"
        elif has_why:
            raw_bonus, source = why_bonus, why_source
        else:
            raw_bonus, source = _QUESTION_BONUS, "default"

        scaled = min(0.50, max(0.0, raw_bonus * float(cfg.question_bonus_scale)))
        return scaled, source

    def score_join(
        self,
        entry: AmbientEntry,
        context: Sequence[AmbientEntry] = (),
        *,
        details: dict[str, float] | None = None,
        cfg: AmbientConfig | None = None,
        learned_scores: Mapping[str, float] | None = None,
    ) -> tuple[float, str]:
        """给「主动接话」打分（0–0.95）并给出理由标签。

        ``context`` 是这条之前的窗口（不含自己）。为什么要它：单条打分对
        「指代式追问」完全瞎——「还差多少个」「那精二呢」既没有实体也没有完整语义，
        只有结合上文才知道在问什么。前文在聊游戏内容时，这类句子才该被接。

        ``details`` 非空时把每一项的贡献写进去：调阈值时要能看出「是话题相关加分
        还是问句加分把它推过线的」，只给一个总分等于让人猜。

        纯规则、可解释：出了误插能指着某一条规则改，而不是对着黑盒调阈值。
        """
        text = (entry.ctx.text or "").strip()
        if not text and not entry.ctx.has_image:
            if details is not None:
                details.clear()
                details["empty"] = 0.0
            return 0.0, "empty"

        if details is not None:
            details.clear()

        def add(name: str, value: float) -> None:
            nonlocal score
            score += value
            if details is not None:
                details[name] = round(value, 3)

        active_cfg = cfg or self._cfg
        lowered = text.lower()
        question_bonus, question_source = self._resolve_question_bonus(text, active_cfg, learned_scores)
        has_question = bool(question_source)
        has_domain = any(word in lowered for word in _DOMAIN_WORDS)

        score = _BASE_BONUS
        if details is not None:
            details["base"] = round(score, 3)
        if has_question:
            add("question", question_bonus)
        if has_domain:
            add("domain", _DOMAIN_BONUS)
        if _ENTITY_RE.search(text):
            add("entity", _ENTITY_BONUS)
        if entry.ctx.has_image:
            # 只有图没有字也算「有内容」：图本身就是可评论的对象，
            # 所以下面「太短」的惩罚不再适用（否则一张图永远接不上）。
            add("image", _IMAGE_BONUS)
        elif len(text) >= 8:
            add("long", _LONG_BONUS)
        elif len(text) <= 3:
            add("short", _SHORT_PENALTY)
        if entry.ctx.at_target:
            # @ 了别人不能一刀切。群里「@A 阿米娅刚才说的对吗」很常见——表面在找 A，
            # 实际在问机器人。按「这句是不是在说机器人」分三档：
            #   点了名 → 轻压（几乎照常接）；机器人刚开过口 → 减半；确实无关 → 全额压。
            if self._name_mentioned(entry, cfg):
                add("at_other_name", _AT_OTHER_PENALTY * _AT_OTHER_NAME_RATIO)
            elif self._self_spoke_within(entry, context):
                add("at_other_self", _AT_OTHER_PENALTY * _AT_OTHER_SELF_RATIO)
            else:
                add("at_other", _AT_OTHER_PENALTY)
        if text in {"?", "？", "??", "？？"}:
            add("bare_question", _BARE_QUESTION_PENALTY)

        bonus, context_reason = self._context_bonus(entry, context)
        add(f"context:{context_reason}" if context_reason else "context", bonus)

        if has_domain and has_question:
            reason = "factual_question"
        elif has_domain:
            reason = "domain_topic"
        elif has_question:
            reason = "question"
        elif entry.ctx.has_image:
            reason = "image"
        else:
            reason = "chime_in"
        if context_reason:
            reason = f"{reason}+{context_reason}"
        total = min(_MAX_JOIN_SCORE, max(0.0, score))
        if details is not None:
            details["total"] = round(total, 3)
        return total, reason

    def _merge(self, entries: Sequence[AmbientEntry]) -> AmbientEntry:
        """把一个人的一段连续发言合成一条虚拟消息。

        为什么必须合并：真人是一句话拆成好几条发的——「那个」/「银灰精二」/
        「需要什么」/「材料啊」，中间还会夹一张图。逐条打分时每一片都不像话
        （4 个字以下直接归零），合起来才是完整的诉求。不合并就会一直漏。
        """
        first = entries[0]
        texts = [_content_text(item.ctx.text) for item in entries]
        images: list[str] = []
        targets: list[str] = []
        for item in entries:
            images.extend(item.ctx.image_urls)
            targets.extend(item.ctx.at_target)
        ctx = replace(
            first.ctx,
            text=" ".join(text for text in texts if text),
            has_image=bool(images) or any(item.ctx.has_image for item in entries),
            image_urls=images,
            at_target=targets,
        )
        # ts 取这一段最后一条：判定「新不新」看的是他说完的时间
        return AmbientEntry(
            ts=entries[-1].ts,
            ctx=ctx,
            is_self=first.is_self,
            blocked=any(item.blocked for item in entries),
        )

    def _pick_candidate(
        self,
        messages: Sequence[AmbientEntry],
        now: float,
    ) -> tuple[tuple[int, int] | None, str]:
        """从尾部往前找「这一轮真正在说的那段话」，返回 ``((起, 止), 找不到的原因)``。

        两件事一起做：

        1. **按人分段**：同一个人的连续发言算一段。群里一段话常被拆成四五条，
           分开评每一片都不像话；合起来才判得出「他在问材料」。
        2. **跳过没有内容的段**：表情、单字回应自成一段且没有内容，跳过它继续往前看。
           否则「一句正经话 + 一个表情」里，有内容的问话连候选都进不去。

        边界：最多往前 ``_SCAN_LOOKBACK`` 条；超过 ``_SCAN_WINDOW_S`` 的不再算
        「这轮在聊的事」；碰到机器人自己的发言就停——那是自问自答。
        """
        tail = len(messages) - 1

        # 「在」「？」这种对机器人上一句的直接回应：字数很少，但前面就是机器人，
        # 它是最该接的一句。纯表情除外（回一个表情没有意义）。
        last = messages[tail]
        if not last.is_self and _is_filler(last) and not _is_emoji_only(last):
            before = tail - 1
            while before >= 0 and _is_emoji_only(messages[before]):
                before -= 1
            if before >= 0 and messages[before].is_self:
                return (tail, tail), ""

        end = tail
        while end >= 0 and tail - end < _SCAN_LOOKBACK:
            anchor = messages[end]
            if now - anchor.ts > _SCAN_WINDOW_S:
                return None, "stale_window"
            if anchor.is_self:
                return None, "self_tail"

            start = end
            while start - 1 >= 0:
                previous = messages[start - 1]
                if previous.is_self or previous.ctx.user_id != anchor.ctx.user_id:
                    break
                if messages[start].ts - previous.ts > _MERGE_GAP_S:
                    break
                if end - start + 1 >= _MERGE_MAX_MSGS:
                    break
                start -= 1

            if not _is_filler(self._merge(messages[start : end + 1])):
                return (start, end), ""
            end = start - 1
        return None, "no_candidate"

    def _is_reply_to_me(
        self,
        messages: Sequence[AmbientEntry],
        index: int,
        cfg: AmbientConfig,
    ) -> bool:
        """候选那句是不是在回应机器人刚才说的话。

        三个条件同时满足：往前跳过表情/单字后，紧挨着的就是机器人自己的发言；
        那句比机器人上次发言更晚（同一条不答第二遍）；距现在不超过 ``reply_window_s``。

        为什么值得单列一条通路（而不是靠加分）：对机器人上一句的回答往往没有问号、
        没有领域词，关键词打分很低，可它恰恰是最该接的一句。

        为什么中间的填充要跳过：回一句之后常跟着两三个表情，
        严格按「紧挨着」判会把这条最该接的话判掉。

        为什么只认「第一个接话的人」：机器人说完话后群里可能连着好几个人说话，
        第二个、第三个是在回上一个人，不是在回它——中间出现过别人说的正经话就不算。
        """
        candidate = messages[index]

        before = index - 1
        while before >= 0 and _is_emoji_only(messages[before]):
            before -= 1
        if before < 0:
            return False
        # 中间隔着别人说的一句正经话 → 这句是在回那个人，不是在回机器人
        if not messages[before].is_self:
            return False
        # 窗口按「机器人说完 → 对方接话」这段算：隔了十分钟才回一句，
        # 那已经是新话题了，不是接着上一句说。
        if candidate.ts - messages[before].ts > cfg.reply_window_s:
            return False
        return True

    def _context_bonus(
        self,
        entry: AmbientEntry,
        context: Sequence[AmbientEntry],
    ) -> tuple[float, str]:
        """前文语境给出的加分；说不清「更该接」时返回 0。

        承接式追问（「那精二呢」「还差多少」）不再要求前文在聊游戏：任何话题下
        接一句「后来呢」都成立，那是聊天，不是知识库问答。

        话题延续仍然看领域：前文在聊游戏时，一句游戏陈述才更值得接。
        """
        if not context:
            return 0.0, ""

        if _is_followup(entry.ctx.text or ""):
            return _CONTEXT_FOLLOWUP_BONUS, "context_followup"

        recent = list(context)[-_CONTEXT_WINDOW:]
        if any(_has_domain(e) for e in recent):
            return _CONTEXT_BONUS, "context_topic"
        return 0.0, ""

    # ---------- 状态更新 ----------

    def note_spoken(
        self,
        group_id: str,
        *,
        reason: str = "",
        images: Sequence[str] = (),
        now: float | None = None,
    ) -> None:
        """记一次发言：进入冷却、消耗配额、维护回复链、启动冷场观察窗口。

        ``reason`` 只用来判回复链：只有 ``reply_to_me`` 算「接着刚才那句往下说」，
        被点名（``addressed``）与主动接话（``join``）都把链归零——那都是新的一段。
        """
        state = self._state(group_id)
        current = self._clock() if now is None else now
        state.last_spoke_at = current
        state.speak_log.append(current)
        state.day_log.append(current)
        state.cold_settled = False
        state.reply_chain = state.reply_chain + 1 if reason == "reply_to_me" else 0
        # 记下评论过的图：下一次同一个 URL 再出现时不再评（见 _GroupState.spoken_images）
        for url in images:
            if url and url not in state.spoken_images:
                state.spoken_images.append(url)

    def note_observed(self, group_id: str, *, now: float | None = None) -> None:
        """记一条「群里有人说话」——参与率闸的分母。

        只存时间戳、不存内容：这道闸只需要知道「群有多热闹」，
        存正文就变成第二份旁听缓冲，既费内存又扩大隐私面。
        """
        state = self._state(group_id)
        current = self._clock() if now is None else now
        state.seen_log.append(current)
        horizon = current - max(60.0, float(self._cfg_for(group_id).ratio_window_s))
        while state.seen_log and state.seen_log[0] < horizon:
            state.seen_log.popleft()

    def note_human_reply(self, group_id: str) -> None:
        """显式告知「有人接话了」：意愿立刻回满（没人接时由冷场结算衰减）。"""
        self._state(group_id).willingness = 1.0

    def willingness(self, group_id: str) -> float:
        """当前意愿系数（观测/测试用）。"""
        return self._state(group_id).willingness

    def reply_chain(self, group_id: str) -> int:
        """当前连续「回我」次数（观测/测试用）。"""
        return self._state(group_id).reply_chain

    # ---------- 内部 ----------

    def _name_mentioned(self, entry: AmbientEntry, cfg: AmbientConfig | None = None) -> bool:
        """文本里是否出现了机器人的名字（不论是否在叫它）。

        ``cfg`` 留空表示用全局配置：纯打分入口（测试、调参脚本）没有群上下文。
        """
        text = (entry.ctx.text or "").strip()
        if not text:
            return False
        names = (cfg or self._cfg).names
        lowered = text.lower()
        return any(name.lower() in lowered for name in names if name)

    def _looks_addressed(self, entry: AmbientEntry, cfg: AmbientConfig | None = None) -> bool:
        """判断这条是不是在跟机器人说话。

        与 :func:`stellar.conversation.trigger.looks_like_summon` 用**同一套规则**。
        两处不一致会留下裂缝：``classify`` 把它当旁听、闸门却当被点名，
        日志里出现 ``would_join reason=addressed``，一旦关掉 ``observe_only``
        就会跑去回答「阿米娅这个干员强吗」这种角色讨论。

        ``origin == "mention"`` 的条目本来就该答（虽然正常不会进旁听缓冲，
        这里保留作为防御）。
        """
        if entry.ctx.origin == "mention":
            return True
        return looks_like_summon(entry.ctx.text or "", (cfg or self._cfg).names)

    def _settle_cold(
        self,
        state: _GroupState,
        messages: Sequence[AmbientEntry],
        now: float,
        cfg: AmbientConfig,
    ) -> None:
        """发言后的观察窗口到期时结算：有人接话就回满意愿，没人接就衰减。"""
        if state.cold_settled or state.last_spoke_at is None:
            return
        if now - state.last_spoke_at < cfg.cold_window_s:
            return

        replied = any(entry.ts > state.last_spoke_at for entry in messages)
        if replied:
            state.willingness = 1.0
        else:
            state.willingness = max(
                float(cfg.willingness_floor),
                state.willingness * float(cfg.cold_decay_ratio),
            )
        state.cold_settled = True

    def _quota_ok(self, state: _GroupState, now: float, cfg: AmbientConfig) -> bool:
        """滑动一小时窗口内的发言数是否还有余量（0 表示不限制）。"""
        quota = int(cfg.quota_per_hour)
        if quota <= 0:
            return True
        while state.speak_log and now - state.speak_log[0] >= 3600.0:
            state.speak_log.popleft()
        return len(state.speak_log) < quota

    def _day_quota_ok(self, state: _GroupState, now: float, cfg: AmbientConfig) -> bool:
        """24 小时窗口内的发言数是否还有余量（0 表示不限制）。"""
        quota = int(cfg.quota_per_day)
        if quota <= 0:
            return True
        while state.day_log and now - state.day_log[0] >= _DAY_S:
            state.day_log.popleft()
        return len(state.day_log) < quota

    def _in_quiet_hours(self, cfg: AmbientConfig) -> bool:
        """当前是否落在免打扰时段（只拦主动开口，被点名早已豁免）。"""
        windows = cfg.quiet_hours
        if not windows:
            return False
        now = self._wall_clock().time()
        for raw in windows:
            span = _parse_quiet_span(raw)
            if span is None:
                continue
            start, end = span
            if start <= end:
                if start <= now < end:
                    return True
            elif now >= start or now < end:
                # 跨午夜（"23:00-07:00"）：两段都在窗口内
                return True
        return False

    def _share_blocked(self, state: _GroupState, now: float, cfg: AmbientConfig) -> bool:
        """参与率是否超限：窗口内「它说了几句 / 群里说了几句」。

        这是唯一**跟随群活跃度自动缩放**的闸：同样的配置，冷清群基本不触发，
        热闹群会把它压到很低频——正是「活跃群聊发言太多」需要的性质。
        分母只算旁听消息（被 @ 的那些不进 watcher），所以群里越热闹、分母越大。
        """
        limit = float(cfg.max_speak_ratio)
        if limit <= 0:
            return False
        window = max(60.0, float(cfg.ratio_window_s))
        seen = sum(1 for ts in state.seen_log if now - ts <= window)
        if seen < max(1, int(cfg.ratio_min_messages)):
            return False
        spoke = sum(1 for ts in state.speak_log if now - ts <= window)
        return spoke / seen > limit

    def _multi_party_blocked(self, messages: Sequence[AmbientEntry], cfg: AmbientConfig) -> bool:
        """群里是否正在「多人快速接力」——这时插话打断感最强。

        只看末尾连续几条而不是整个窗口：隔了几分钟的多人发言不叫接力，
        叫各说各的。只数不同的人，同一个人连发几句不算「多人在聊」。
        """
        if not cfg.suppress_multi_party:
            return False
        gap = max(1.0, float(cfg.multi_party_gap_s))
        speakers: set[str] = set()
        previous_ts: float | None = None
        for entry in reversed(list(messages[-_MULTI_PARTY_WINDOW:])):
            if entry.is_self:
                continue
            if previous_ts is not None and previous_ts - entry.ts > gap:
                break
            speakers.add(entry.ctx.user_id or entry.name)
            previous_ts = entry.ts
            if len(speakers) >= _MULTI_PARTY_SPEAKERS:
                return True
        return False

    def _self_spoke_within(
        self,
        entry: AmbientEntry,
        context: Sequence[AmbientEntry],
    ) -> bool:
        """机器人在「刚开过口」的窗口内是否在这个话头里说过话。"""
        since = entry.ts - _AT_OTHER_SELF_WINDOW_S
        return any(item.is_self and item.ts >= since for item in context)

    def _judge_worthy(self, effective: float, cfg: AmbientConfig) -> bool:
        """这一轮要不要请判官再看一眼：只在灰区花这次调用。"""
        if not cfg.judge_enabled:
            return False
        high = float(cfg.judge_max_score)
        if high <= 0:
            return False
        return float(cfg.judge_min_score) <= effective <= high

    def _state(self, group_id: str) -> _GroupState:
        state = self._states.get(group_id)
        if state is None:
            state = _GroupState()
            self._states[group_id] = state
            self._enforce_state_limit()
        return state

    def _enforce_state_limit(self) -> None:
        """状态表不设上限会随群聊数量无限增长；超出两倍上限时砍掉最旧的一半。"""
        limit = max(1, int(self._cfg.max_groups))
        while len(self._states) > limit * 2:
            self._states.pop(next(iter(self._states)), None)


JoinHandler = Callable[
    [RequestContext, ParticipationDecision, Sequence[AmbientEntry]],
    Awaitable["str | None"],
]

# 判定出口：不发言、被闸门拦下、被判官否决、observe_only 都走它。
# 与 ``JoinHandler`` 的区别是同步、不等待结果——它只负责把判定包交出去（记记录）。
DecisionHandler = Callable[[RequestContext, ParticipationDecision, Sequence[AmbientEntry]], None]


class AmbientWatcher:
    """旁听调度器：收消息 → 入缓冲 → debounce → 判定 → （可选）交给 Agent。

    debounce 是「等别人说完」的物理实现：每来一条消息就把计时器重置，
    静默满 ``quiet_gap_s`` 才评估一次。这样评估次数从「每条一次」降到「每个话轮一次」，
    也天然避开了「别人正在打字」的时机。
    """

    def __init__(
        self,
        buffer: AmbientBuffer,
        gate: ParticipationGate,
        cfg: AmbientConfig,
        on_join: JoinHandler | None = None,
        judge: Judge | None = None,
        control: GroupControl | None = None,
        on_decision: DecisionHandler | None = None,
        cfg_of: Callable[[str], AmbientConfig] | None = None,
        seen_of: Callable[[str], int] | None = None,
        style_min_of: Callable[[str], int] | None = None,
    ) -> None:
        self._buffer = buffer
        self._gate = gate
        self._cfg = cfg
        # 分群覆盖：debounce、最小窗口、观察模式和预算都按群取
        self._cfg_of = cfg_of
        self._seen_of = seen_of
        self._style_min_of = style_min_of
        self._on_join = on_join
        self._judge = judge
        self._control = control
        self._on_decision = on_decision
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # 每个群最多一次接话在生成。新消息会取消 debounce，但**不能**取消已经
        # 开始的那次生成：它的话可能已经发出去了，中断后缓冲里就没有「我说过」，
        # 复读闸会形同虚设，同一句梗换个说法又能再说一遍。
        self._joins: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        # 机器人自己的显示名（transcript 里要能看出「这句是我说的」）
        self._bot_name = cfg.names[0] if cfg.names else "阿米娅"
        self.would_join_count = 0
        self.join_count = 0

    def set_judge(self, judge: Judge | None) -> None:
        """热重载同步判官（``None`` = 关闭）。

        ``judge_enabled`` 是每轮现读的，但判官实例是装配时建的：开了开关却不补实例，
        灰区判定会静默退回「不确认」。
        """
        self._judge = judge

    # ---------- 外部接口 ----------

    def _cfg_for(self, group_id: str) -> AmbientConfig:
        """该群生效的接话参数；解析失败退回全局值，旁听链路不能停。"""
        if self._cfg_of is None:
            return self._cfg
        try:
            return self._cfg_of(group_id)
        except Exception:  # 覆盖文件损坏、并发写盘等
            return self._cfg

    def _observe_target(self, group_id: str, cfg: AmbientConfig) -> int:
        """本群自动观察期消息门槛（0 = 未开启自动观察期）。"""
        explicit = max(0, int(getattr(cfg, "observe_min_messages", 0) or 0))
        if explicit > 0:
            return explicit
        if getattr(cfg, "observe_follow_style", False):
            if self._style_min_of is not None:
                try:
                    return max(0, int(self._style_min_of(group_id)))
                except Exception:
                    return 200
            return 200
        return 0

    def _observed_seen(self, group_id: str) -> int:
        seen = self._buffer.observed_count(group_id)
        if self._seen_of is not None:
            try:
                seen = max(seen, int(self._seen_of(group_id)))
            except Exception:
                pass
        return seen

    def observe_status(self, group_id: str) -> dict[str, Any]:
        """该群当前观察期进度（供控制台展示）。"""
        cfg = self._cfg_for(group_id)
        target = self._observe_target(group_id, cfg)
        seen = self._observed_seen(group_id)
        return {
            "active": bool(target > 0 and seen < target),
            "seen": seen,
            "target": target,
            "observe_only": bool(cfg.observe_only),
        }

    def observe(self, group_id: str, ctx: RequestContext, *, blocked: bool = False) -> None:
        """旁听到一条消息：入缓冲并重置该群的评估计时器。

        ``blocked=True`` 表示发言人在本群被「接收但不回应」：消息照样进上下文，
        但闸门会跳过它，不会拿它当接话对象。
        """
        if self._closed or not group_id or not self._cfg_for(group_id).enabled:
            return
        self._buffer.push(group_id, ctx, blocked=blocked)
        # 参与率闸的分母：只记时间戳，不记内容
        self._gate.note_observed(group_id)
        self._reschedule(group_id)

    def remember(self, group_id: str, ctx: RequestContext) -> None:
        """只入缓冲、不触发评估：给被点名的消息用。

        为什么不能直接调 :meth:`observe`：它会重置 debounce，还会把这条消息
        算进参与率的分母——而被 @ 的消息已经由主链路回答了，旁听侧不该再评一次。

        为什么被点名的也要记：不记的话，下一次别人问「那刚才那个呢」，
        缓冲里只剩机器人的回答，没有引发回答的那个问题，上下文是断的。
        """
        if self._closed or not group_id or not self._cfg_for(group_id).enabled:
            return
        self._buffer.push(group_id, ctx)

    async def aclose(self) -> None:
        """停止全部待评估与在跑的接话（重复调用安全）。"""
        self._closed = True
        tasks = list(self._tasks.values()) + list(self._joins.values())
        self._tasks.clear()
        self._joins.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def drain(self) -> None:
        """等待当前所有待评估任务与接话跑完（测试与优雅退出用）。"""
        for _ in range(16):
            pending = [
                task
                for task in list(self._tasks.values()) + list(self._joins.values())
                if not task.done()
            ]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    # ---------- 内部 ----------

    def _reschedule(self, group_id: str) -> None:
        """把该群的评估任务换成「从现在起再等 quiet_gap_s」。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 没有事件循环（纯同步调用）时放弃调度，不影响缓冲

        previous = self._tasks.pop(group_id, None)
        if previous is not None and not previous.done():
            previous.cancel()
        self._tasks[group_id] = loop.create_task(self._debounced(group_id))

    async def _debounced(self, group_id: str) -> None:
        """等静默窗口结束再评估；期间被取消即说明又来了新消息。"""
        task = asyncio.current_task()
        log = get_logger(f"ambient:{group_id}", stage="ambient")
        try:
            await asyncio.sleep(max(0.0, float(self._cfg_for(group_id).quiet_gap_s)))
            await self._evaluate(group_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 旁听链路绝不能把主流程带崩
            log.warning(f"evaluate failed err={type(exc).__name__}: {exc}")
        finally:
            if self._tasks.get(group_id) is task:
                self._tasks.pop(group_id, None)

    async def _evaluate(self, group_id: str) -> None:
        """跑一次判定；命中后按 ``observe_only`` 决定只记录还是真的发言。"""
        log = get_logger(f"ambient:{group_id}", stage="ambient")
        started = time.monotonic()
        cfg = self._cfg_for(group_id)
        # 被要求闭嘴期间一次都不评估：连打分都不做。日志里留一行 muted，
        # 排查「为什么一句话都没接」时能直接排除这一层。
        if self._control is not None and self._control.silenced(group_id):
            log.info(f"silent reason=muted remaining={self._control.remaining(group_id):.0f}s")
            return

        running = self._joins.get(group_id)
        if running is not None and not running.done():
            # 上一轮还在生成：此时再开一轮，两句话会几乎同时落地，而且各自都
            # 看不到对方说了什么。群里看到的就是同一个梗被换个说法连说两遍。
            log.info("join still generating, skip this turn")
            return

        messages = self._buffer.recent(group_id)
        if len(messages) < max(1, int(cfg.min_window_messages)):
            return

        decision = self._gate.evaluate(group_id, messages)
        if not decision.should_speak:
            # INFO 而不是 DEBUG：线上默认级别就是 INFO，而「为什么一句话都没接」
            # 恰恰只能从这条日志看出来。一个话轮一条，量随静默窗口收敛，不会刷屏。
            tail = messages[-1].ctx.text or ""
            if not tail and messages[-1].ctx.has_image:
                tail = "[image]"
            # focus 才是这次真正在评的那句；tail 只是窗口最后一条。两者不同时，
            # 说明判定往前跳过了表情/单字——只打 tail 会让人误判成「表情被拒了」。
            log.info(
                f"silent reason={decision.reason} score={decision.score:.2f} "
                f"effective={decision.confidence:.2f} willingness={decision.willingness:.2f} "
                f"chain={decision.reply_chain} window={len(messages)} "
                f"focus={decision.focus_text[:30]!r} tail={tail[:30]!r}"
            )
            self._publish(messages[-1].ctx, decision, messages, started)
            return

        if cfg.observe_only or self._on_join is None:
            self.would_join_count += 1
            decision.detail["observe_only"] = True
            log.info(
                f"would_join action={decision.action} reason={decision.reason} "
                f"confidence={decision.confidence:.2f} score={decision.score:.2f} "
                f"chain={decision.reply_chain} window={len(messages)} observe_only=true"
            )
            self._publish(messages[-1].ctx, decision, messages, started)
            return

        target = self._observe_target(group_id, cfg)
        if target > 0 and decision.reason != "addressed":
            seen = self._observed_seen(group_id)
            if seen < target:
                self.would_join_count += 1
                decision.detail["observing"] = {
                    "seen": seen,
                    "target": target,
                    "remaining": target - seen,
                }
                log.info(
                    f"would_join action={decision.action} reason={decision.reason} "
                    f"confidence={decision.confidence:.2f} score={decision.score:.2f} "
                    f"chain={decision.reply_chain} window={len(messages)} observing={seen}/{target}"
                )
                self._publish(messages[-1].ctx, decision, messages, started)
                return

        # 灰区判官：本地分刚过线、拿不准「这句是不是在跟别人说话」时，再花一次小模型调用。
        # **只有明确的否才改判**：超时、异常、返回格式不认识一律按放行——
        # 判官是锦上添花，它挂了不能让机器人变成哑巴。
        if decision.needs_judge and self._judge is not None:
            judge_started = time.monotonic()
            events: list[dict[str, Any]] = []

            def collect(
                stage: str,
                name: str,
                *,
                summary: str = "",
                level: str = "info",
                data: dict[str, Any] | None = None,
            ) -> None:
                """判官的事件先收在这里，判定包一起交给回复记录。"""
                events.append(
                    {"stage": stage, "name": name, "summary": summary, "level": level, "data": data}
                )

            try:
                verdict = await asyncio.wait_for(
                    self._judge.confirm(group_id, messages, decision, trace=collect),
                    timeout=max(0.5, float(cfg.judge_timeout_s) + 0.5),
                )
            except Exception as exc:  # 判官失败必须降级放行
                log.warning(f"judge failed err={type(exc).__name__}: {exc}, fallback=pass")
                verdict = None
            decision.detail["judge"] = {
                "verdict": verdict,
                "label": "接" if verdict is True else "不接" if verdict is False else "无法判断（放行）",
                "ms": int((time.monotonic() - judge_started) * 1000),
                "fallback": "pass" if verdict is None else "",
            }
            decision.detail["judge_events"] = events
            if verdict is False:
                log.info(
                    f"judge rejected action={decision.action} reason={decision.reason} "
                    f"score={decision.score:.2f} effective={decision.confidence:.2f} "
                    f"focus={decision.focus_text[:30]!r}"
                )
                self._publish(messages[-1].ctx, decision, messages, started)
                return

        log.info(
            f"join attempt action={decision.action} reason={decision.reason} "
            f"confidence={decision.confidence:.2f} chain={decision.reply_chain} window={len(messages)}"
        )
        # 判定耗时随判定包一起走：开口的那一回合由 Pipeline.handle_ambient 落记录
        decision.detail["evaluate_ms"] = int((time.monotonic() - started) * 1000)
        # 接话放到独立任务里跑：debounce 会被下一条消息取消，而已经开始的生成
        # 不能跟着丢——结果（含「自己说过的话」入缓冲）必须收尾。
        self._joins[group_id] = asyncio.create_task(
            self._deliver(group_id, messages[-1].ctx, decision, messages)
        )

    def _publish(
        self,
        ctx: RequestContext,
        decision: ParticipationDecision,
        messages: Sequence[AmbientEntry],
        started: float,
    ) -> None:
        """把「没开口」的判定包交给装配层（回复记录）；回调异常不能影响旁听链路。"""
        if self._on_decision is None:
            return
        decision.detail["evaluate_ms"] = int((time.monotonic() - started) * 1000)
        try:
            self._on_decision(ctx, decision, messages)
        except Exception as exc:  # 记录是旁路
            get_logger(stage="ambient").debug(
                f"decision callback skipped err={type(exc).__name__}: {exc}"
            )

    async def _deliver(
        self,
        group_id: str,
        ctx: RequestContext,
        decision: ParticipationDecision,
        messages: Sequence[AmbientEntry],
    ) -> None:
        """跑一次接话并把结果写回状态；不随 debounce 取消而中断。"""
        log = get_logger(f"ambient:{group_id}", stage="ambient")
        # 用 wait 而不是裸 await：外层必须有一道**不依赖下层响应取消**的硬上限，
        # 否则下层请求挂住时会话轮一直被占着，预算形同虚设。
        task = asyncio.create_task(self._on_join(ctx, decision, messages))
        grace = max(1.0, float(self._cfg_for(group_id).budget_s)) + _JOIN_HARD_GRACE_S
        try:
            done, _ = await asyncio.wait({task}, timeout=grace)
            if not done:
                task.cancel()
                log.warning(f"join hard timeout after {grace:.0f}s, abandoned")
                return
            try:
                spoken = task.result()
            except Exception as exc:  # 主动路径失败必须静默
                log.warning(f"join failed err={type(exc).__name__}: {exc}")
                return

            if not spoken:
                # 模型自己判断「这轮没什么可说」是合法结果（接话提示词里的 SILENT_TOKEN）。
                # 这种轮次不能占冷却和配额：否则十次「想了想不说」就把一小时的额度烧光了，
                # 真正值得开口的时候反而被自己锁住。
                log.info("join skipped by model, cooldown not consumed")
                return

            self._gate.note_spoken(
                group_id,
                reason=decision.reason,
                # 这一段里出现过的图都算「已评论」：同图不重复评，见 evaluate 的 image_seen
                images=[url for item in messages for url in item.ctx.image_urls],
            )
            self.join_count += 1
            # 这里刻意只记 debug：真正发出的那条由 Pipeline.handle_ambient 记 INFO。
            # 两处都打 INFO 会让同一条接话出现两行，按日志数发言条数会翻倍。
            log.debug(f"join recorded action={decision.action} chars={len(spoken)}")
            # 自己说过的话也入缓冲：否则下一句判不出是在回我，
            # 模型生成时也看不到自己刚才问了什么。称呼按群取：有的群叫它兔兔。
            names = self._cfg_for(group_id).names
            self._buffer.push_self(group_id, spoken, name=names[0] if names else self._bot_name)
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as exc:  # 旁听链路失败只记日志
            log.warning(f"join deliver failed err={type(exc).__name__}: {exc}")
        finally:
            if self._joins.get(group_id) is asyncio.current_task():
                self._joins.pop(group_id, None)


__all__ = [
    "Action",
    "AmbientBuffer",
    "AmbientEntry",
    "AmbientWatcher",
    "ParticipationDecision",
    "ParticipationGate",
    "format_transcript",
]
