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

import random
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from datetime import time as dt_time
from typing import TYPE_CHECKING, Any

from stellar.config import AmbientConfig
from stellar.conversation.ambient_store import (
    Action,
    AmbientBuffer,
    AmbientEntry,
    AmbientStore,
    ParticipationDecision,
    _clip,
    _silent,
    format_transcript,
)
from stellar.conversation.ambient_watcher import (
    AmbientWatcher,
    DecisionHandler,
    JoinHandler,
)
from stellar.conversation.trigger import looks_like_summon
from stellar.core.logging import get_logger

if TYPE_CHECKING:
    # 只用于类型：判官实现反过来要 import 本模块的 AmbientEntry，
    # 放在运行时 import 会成环。
    pass


_log = get_logger(stage="ambient")

# 旁听落盘的节流间隔（秒）：同群 2 秒内只写一次，丢这点增量对「刚才聊了什么」没有影响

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


__all__ = [
    "Action",
    "AmbientBuffer",
    "AmbientEntry",
    "AmbientStore",
    "AmbientWatcher",
    "DecisionHandler",
    "JoinHandler",
    "ParticipationDecision",
    "ParticipationGate",
    "format_transcript",
]
