"""主链路辅助函数、会话串行闸（SessionGate）与全局并发限流（ConcurrencyLimiter）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from difflib import SequenceMatcher
from typing import Any

from stellar.agent.prompt import SILENT_TOKEN
from stellar.conversation.ambient import AmbientEntry, ParticipationDecision, format_transcript
from stellar.conversation.reply import clean_text, strip_role_prefixes
from stellar.core.contracts import RequestContext
from stellar.core.errors import ServiceBusy, SessionBusy
from stellar.core.journal import (
    BLOCK_LIMIT,
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_WARN,
    STATUS_DEGRADED,
    STATUS_ERROR,
    STATUS_OK,
    TEXT_LIMIT,
    clip,
    event,
    short_urls,
)

# 图片不落记忆，用这个标记替代，让历史里的「上一轮」仍然读得通
IMAGE_MEMORY_MARK = "〔图片〕"


def _memory_text(text: str, image_count: int) -> str:
    """构造写入记忆的用户侧文本：保留文字，图片只留标记。"""
    if image_count <= 0:
        return text
    return f"{text}{IMAGE_MEMORY_MARK}".strip() if text else IMAGE_MEMORY_MARK


# 引用内容在日志里的预览长度：只为核对「解出来的是不是有用的内容」。
_QUOTED_PREVIEW_CHARS = 120


def _speech_text(text: str) -> str:
    """把分条正文整理成适合朗读的一句：段与段之间补句号。

    正文按空行分条，而行尾通常不带标点（人设要求「行末不加句号」）。直接把换行
    抹成空格会连读成一长串，所以每段之间补一个句号当停顿。
    """
    parts = [
        line.strip().rstrip("。．.！!？?，,；;")
        for line in (text or "").splitlines()
        if line.strip()
    ]
    return "。".join(part for part in parts if part)


def _preview(text: str, limit: int = _QUOTED_PREVIEW_CHARS) -> str:
    """把引用内容压成一行可读的日志预览（换行合并、超长截断）。"""
    flat = " ".join((text or "").split())
    if not flat:
        return "''"
    suffix = "…" if len(flat) > limit else ""
    return repr(flat[:limit] + suffix)


def _join_focus(
    decision: ParticipationDecision, transcript: Sequence[AmbientEntry]
) -> tuple[str, bool]:
    """判定层实际评的那一段，渲染成锚点写进接话提示词。

    为什么不能只把整段记录摆给模型：窗口里三十行「昵称：内容」长得一样，模型按
    「哪件事最显眼」挑，线上表现为接三四条之前的旧话题、对刚落的那句视而不见。
    锚点取 ``focus_index``（判定与生成用同一段，才谈得上一致），索引失效就退回尾条。

    返回值第二项表示锚点后面还剩几条：那些只是表情/图，得在提示词里说明白，
    否则模型会以为「最后几条还没被点到」，又回去找别的话题。
    """
    items = list(transcript)
    if not items:
        return "", False
    span = (decision.detail or {}).get("focus_index")
    if isinstance(span, (list, tuple)) and len(span) == 2:
        start, end = int(span[0]), int(span[1])
        if 0 <= start <= end < len(items):
            picked = items[start : end + 1]
            # 「甲：〔图片〕 / 乙：〔图片〕」当锚点等于没指：图本身就在附件里，
            # 说清楚「是这几张」比复述一行占位符有用
            if all(not (item.ctx.text or "").strip() for item in picked):
                who = "、".join(dict.fromkeys(item.name for item in picked))
                return f"最后附的图（{who} 刚发的）", False
            # 一段话常被拆成几条发：锚点压成一行，括号里分行会把「同一句」割开
            line = format_transcript(picked, max_chars=400).replace("\n", " / ")
            return line, end < len(items) - 1
    return items[-1].render(), False


def _inbound_payload(ctx: RequestContext) -> dict[str, Any]:
    """入向的完整快照：平台给了什么、被判成什么，一处看全。

    ``raw_payload`` 是平台原始事件体（``Message.message``）：上游字段改名或某段引用
    解不出来时，只有它还留着「本来长什么样」。
    """
    payload = getattr(ctx.raw, "message", None)
    return {
        "origin": ctx.origin,
        "channel": ctx.channel,
        "channel_id": ctx.channel_id,
        "guild_id": ctx.guild_id or "",
        "message_id": ctx.message_id,
        "session_key": ctx.session_key,
        "user": {"id": ctx.user_id, "name": ctx.nickname, "admin": bool(ctx.is_admin)},
        "text": clip(ctx.text or "", TEXT_LIMIT),
        "chars": len(ctx.text or ""),
        "voice": bool(ctx.has_voice),
        "images": short_urls(list(ctx.image_urls)),
        "image_count": len(ctx.image_urls),
        "at_target": list(ctx.at_target),
        "faces": [str(face) for face in (ctx.faces or [])],
        "reference_message_id": ctx.reference_message_id or "",
        "quoted": (
            {
                "kind": ctx.quoted_kind or "",
                "sender": ctx.quoted_sender or "",
                "text": clip(ctx.quoted_text or "", TEXT_LIMIT),
                "chars": len(ctx.quoted_text or ""),
                "images": short_urls(list(ctx.quoted_images)),
            }
            if ctx.has_quoted
            else None
        ),
        "raw_payload": (
            clip(json.dumps(payload, ensure_ascii=False, default=str), BLOCK_LIMIT)
            if isinstance(payload, dict)
            else ""
        ),
    }


def _finish(rec: dict[str, Any] | None, *, mode: str, ms: int) -> None:
    """链路终点：把最终状态写成一个事件，时间线上才看得出「走到哪一步结束」。"""
    if rec is None:
        return
    status = str(rec.get("status") or STATUS_OK)
    # 分支里可能已把模式改成 command / skip：以记录上的为准，参数只是兜底
    actual_mode = str(rec.get("mode") or mode)
    notes = list(rec.get("notes") or [])
    level = LEVEL_ERROR if status == STATUS_ERROR else LEVEL_WARN if status == STATUS_DEGRADED else LEVEL_INFO
    event(
        rec,
        "done",
        "finish",
        summary=f"结束 · {actual_mode} · {status} · {ms}ms" + (f" · {notes[-1]}" if notes else ""),
        level=level,
        data={
            "mode": actual_mode,
            "status": status,
            "ms": ms,
            "notes": notes,
            "stages": list(rec.get("stages") or []),
            "outbound_chars": len(str((rec.get("outbound") or {}).get("text") or "")),
        },
    )


def _trace_sink(rec: dict[str, Any] | None):
    """把记录包成 Agent 用的事件回调；``rec`` 为空时返回 ``None``（不打点）。"""
    if rec is None:
        return None

    def sink(
        stage: str,
        name: str,
        *,
        summary: str = "",
        level: str = LEVEL_INFO,
        data: dict[str, Any] | None = None,
    ) -> None:
        event(rec, stage, name, summary=summary, level=level, data=data)

    return sink


# 低于这个分的判定不落记录：低分闲聊每个话轮都有，记下来只会淹掉高分回合。
# 日志里仍有 ``silent reason=...`` 那一行，这里只筛「值得占一条时间线」的。
_AMBIENT_SKIP_SCORE = 0.35


def _worth_ambient_record(decision: ParticipationDecision, detail: dict[str, Any]) -> bool:
    """这条「没开口」的判定值不值得落记录。"""
    if detail.get("judge_events"):
        return True  # 判官执行过：筛选链路必须可回看
    if decision.action != "silent":
        return True  # 本地分已过线，是被后置闸门（配额/冷却/参与率/概率）拦下的
    return float(decision.score or 0) >= _AMBIENT_SKIP_SCORE


def _send_listener(rec: dict[str, Any] | None, proactive: bool):
    """把「第几条发出去了」记成事件；``rec`` 为空时返回 ``None``。"""
    if rec is None:
        return None

    def on_sent(index: int, total: int, chunk: str, ok: bool, ms: int) -> None:
        event(
            rec,
            "send",
            "chunk",
            summary=f"分片 {index + 1}/{total} {'已发' if ok else '发送失败'} · {ms}ms · {len(chunk)} 字",
            level=LEVEL_INFO if ok else LEVEL_ERROR,
            data={
                "index": index + 1,
                "total": total,
                "chars": len(chunk),
                "ms": ms,
                "ok": ok,
                # 第一条带锚点被动回复，之后才可能走主动消息
                "at": index == 0,
                "proactive": proactive and index > 0,
                "text": clip(chunk, TEXT_LIMIT),
            },
        )

    return on_sent


def _note_step(rec: dict[str, Any] | None, name: str, before: str, after: str, **extra: Any) -> None:
    """记一步后处理：debug 要看的是「哪一步把内容吃掉了」。"""
    note = str(extra.get("note") or "")
    event(
        rec,
        "post",
        name,
        summary=f"{name}：{len(before)} → {len(after)} 字" + (f" · {note}" if note else ""),
        level=LEVEL_INFO if before != after else LEVEL_DEBUG,
        data={
            "before_chars": len(before),
            "after_chars": len(after),
            "removed": len(before) - len(after),
            "after": clip(after, TEXT_LIMIT),
            **extra,
        },
    )


def _soft_trim(text: str, limit: int) -> str:
    """按句末标点软截断：接话被拦腰砍断比短一点更难看。"""
    text = clean_text(text)
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[:limit]
    for mark in ("。", "！", "？", "…", "\n"):
        position = head.rfind(mark)
        if position >= limit * 0.5:
            return head[: position + 1].strip()
    return head.strip()


# 模型偶尔不输出约定的 ``-``，而是写一句解释自己不发言的话；它不是发言，不能进群。
# 判据刻意窄（短 + 说「我/这轮」+ 否定 + 发言类词 + 不在对「你」说话 + 不是问句）：
# 放宽会吞掉正常接话（「这个你不用回复」是建议）。
_SILENT_SPEAK_WORDS = (
    "开口",
    "说话",
    "发言",
    "插话",
    "接话",
    "搭话",
    "出声",
    "回复",
    # 「接的点 / 能接的」：说的是「没东西可接」，不是「说/不说」
    "接的点",
    "能接的",
)
_SILENT_NEGATIONS = ("不用", "不需要", "无需", "不必", "没必要", "先不", "就不", "不该", "没有")
_SILENT_SELF_WORDS = ("我", "这轮", "本轮", "这句", "这次", "这局")
_SILENT_MAX_CHARS = 30

# 整句就是一句「不发言」的声明（去掉括号标点后**完全**相等才算）。
# 用相等而不是包含：像「这类邮件不用回复」这种正常回答不能被误杀。
_SILENT_DECLARATIONS = frozenset(
    {"不发言", "不插话", "不说话", "不回复", "不必回复", "无需回复", "保持沉默", "沉默", "跳过", "skip"}
)


def _strip_wrapping(text: str) -> str:
    """去掉首尾的破折号、括号与标点（``【不发言】`` / ``（不用开口）`` → 声明本身）。"""
    return text.strip().strip("【】（）()「」『』[]<>《》。，,.!！?？~～\"'“”‘’ \t\n")


# 整条消息被一对括号包住 = 旁白。措辞每次都会变，括号这个形状不会，
# 所以按形状判定而不是靠词表——词表只能追着改。
# 上限按「一句旁白能有多长」定：判的是形状，不是长度；卡太紧会把说长了的旁白放走。
_NARRATION_MAX_CHARS = 200
_PAREN_PAIRS = {"（": "）", "(": ")", "【": "】", "「": "」", "『": "』"}


def _is_whole_parenthetical(text: str) -> bool:
    """整条消息是否**从头到尾**被同一对括号包住（允许嵌套）。

    用配对深度而不是首尾字符：``（我觉得）银灰精二要四个（大概）`` 也以括号开头结尾，
    但它是正常发言——第一个括号在中途就闭合了，不能当成旁白吞掉。

    括号一直没闭合也算旁白：模型说到一半被截断时，留下的是半句「（不接：…」，
    发进群比沉默更像故障。
    """
    body = (text or "").strip()
    if not body or len(body) > _NARRATION_MAX_CHARS:
        return False
    if _PAREN_PAIRS.get(body[0]) is None:
        return False

    depth = 0
    for index, char in enumerate(body):
        if char in _PAREN_PAIRS:
            depth += 1
        elif char in _PAREN_PAIRS.values():
            depth -= 1
            if depth == 0:
                # 第一对括号正好在末尾闭合 → 整条就是一段旁白
                return index == len(body) - 1
            if depth < 0:
                return False
    return True


# 开头括号里出现这些词，才认定它是「旁白」而不是正常的插话
# （「（我觉得）银灰精二要四个」里的括号是语气，不是旁白，不能剥）。
_NARRATION_HINTS = (
    "不接",
    "不发言",
    "不说话",
    "不回复",
    "不开口",
    "不用",
    "无需",
    "跳过",
    "沉默",
    "这轮",
    "旁白",
    "另附",
)


def _strip_leading_narration(text: str) -> str:
    """去掉开头那段括号旁白，只留正文。

    ``（不接：这几条在聊别的）不过我记得那部片子`` → ``不过我记得那部片子``。
    开头的括号没闭合、或者括号占满整条时原样返回，交给「整条旁白」判定处理。
    括号里没有旁白词的一律不动：``（我觉得）银灰精二要四个`` 是正常发言。
    """
    body = (text or "").strip()
    if not body or _PAREN_PAIRS.get(body[0]) is None:
        return body
    depth = 0
    for index, char in enumerate(body):
        if char in _PAREN_PAIRS:
            depth += 1
        elif char in _PAREN_PAIRS.values():
            depth -= 1
            if depth == 0:
                head = body[: index + 1]
                if not any(hint in head for hint in _NARRATION_HINTS):
                    return body
                return body[index + 1 :].strip() or body
            if depth < 0:
                return body
    return body


def _declares_no_speech(text: str) -> bool:
    """是不是一句「这次我不说」的自我声明（而不是真的想发言）。"""
    if _strip_wrapping(text) in _SILENT_DECLARATIONS:
        return True
    if len(text) > _SILENT_MAX_CHARS:
        return False
    if "你" in text or "?" in text or "？" in text:
        # 在对「你」说话、或者是个问句 → 那是在答话，不是声明
        return False
    if not any(word in text for word in _SILENT_SELF_WORDS):
        return False
    if not any(word in text for word in _SILENT_SPEAK_WORDS):
        return False
    # 否定有两种写法：「不用/无需…」和直接粘在动词前的「不说话 / 不接话」。
    # 后者不能用裸「不」判断——「我不太会接话」是正常回答，不是声明。
    if any(word in text for word in _SILENT_NEGATIONS):
        return True
    return any(f"不{word}" in text for word in _SILENT_SPEAK_WORDS)


def _is_silent_answer(text: str) -> bool:
    """判断模型是否在表示「这次不发言」。

    四种形态都算沉默：

    1. 约定的 ``-``（可能带前缀或说明，如 ``-（这轮不用我开口）``）；
    2. 纯标点（``——`` / ``……`` / ``。``）——一个没有文字或数字的回复发进群里，
       比沉默更像故障；
    3. **用人话声明不发言**（``这轮不用我开口``）：模型把「说明」当成了回复；
    4. **带 chat 角色标记的沉默**（``-\n\nAssistant: -``）：模型把对话格式也吐了出来。

    实现按**行**判：剥掉角色标记后逐行看还剩下多少「真内容」（含字母或数字的行）。
    一行都不剩 = 沉默；只剩一行才进一步判「是不是在声明不发言」——多行说明它在
    正常组织语言，不该被吞。
    """
    stripped = (text or "").strip()
    if not stripped:
        return True

    # 先剥角色标记：`-\n\nAssistant: -` → 两行 `-`
    cleaned = strip_role_prefixes(stripped)
    # 约定的标记本身（当前是 `-`）永远算沉默，不受下面按行判定的影响
    if cleaned.strip() == SILENT_TOKEN:
        return True
    # 整条被一对括号包住 = 旁白（措辞会变，形状不会）
    if _is_whole_parenthetical(cleaned.strip()):
        return True

    meaningful: list[str] = []
    for line in cleaned.splitlines():
        # 行首的破折号/减号是静默标记或列表符号，不参与「有没有内容」的判断
        body = line.strip().lstrip("-—–").strip()
        if body and any(char.isalnum() for char in body):
            meaningful.append(body)
    if not meaningful:
        return True
    if len(meaningful) > 1:
        return False
    return _declares_no_speech(meaningful[0])

def _drop_silent_lines(text: str) -> str:
    """去掉整行只有静默标记（``-`` / ``—``）的行。

    模型有时先写一行 ``-`` 再补内容（``-\n\nAssistant: 银灰精二需要…``）：
    那一行是它在犹豫，发进群就是一个孤零零的短横。只删「整行就是标记」的行，
    列表项（``- 4 个近卫双芯片``）不受影响。
    """
    kept = [line for line in (text or "").splitlines() if line.strip().strip("-—–").strip()]
    return "\n".join(kept).strip()


# 复读判定，任一命中即算重复：
# - 整句相似度 ≥ _REPEAT_RATIO：抓住「换个说法再说一遍」，又不误伤「同话题、不同观点」；
# - 开头 _REPEAT_PREFIX 个字相同：同一句开场白接同一个观点时，整句相似度可能不到阈值；
# - 共享一段 ≥ _REPEAT_SPAN 字的连续文字：同一个梗换个说法时整句相似度可能很低。
#   只对 _REPEAT_SPAN_MAX 字以内的短句生效，长回答里四字短语撞车很常见。
_REPEAT_RATIO = 0.6
_REPEAT_PREFIX = 6
_REPEAT_SPAN = 4
_REPEAT_SPAN_MAX = 60
# 只看最近 _REPEAT_WINDOW_S 内自己说过的话：更早的话题已经翻篇，重提它不算复读。
_REPEAT_WINDOW_S = 1800.0


def _shares_opening(left: str, right: str, *, length: int = _REPEAT_PREFIX) -> bool:
    """两句的开头是否雷同（按字数，不是整句相似度）。"""
    if len(left) < length or len(right) < length:
        return False
    return left[:length] == right[:length]


def _shares_span(
    left: str,
    right: str,
    *,
    length: int = _REPEAT_SPAN,
    limit: int = _REPEAT_SPAN_MAX,
) -> bool:
    """两句是否共享一段 ``length`` 字以上的连续文字（同一个具体说法）。"""
    if len(left) < length or len(right) < length:
        return False
    if len(left) > limit or len(right) > limit:
        return False
    match = SequenceMatcher(None, left, right, autojunk=False).find_longest_match(
        0, len(left), 0, len(right)
    )
    return match.size >= length


def _repeat_of_self(text: str, recent: Sequence[str], *, ratio: float = _REPEAT_RATIO) -> str:
    """返回与 ``text`` 过近的历史发言；没有则返回空串。

    接话最容易犯的错不是长，而是复读：同一个观点、同一个自嘲，换个开头又说一遍。
    旁听记录里能看见自己的发言，但那只是软约束——这里落一道确定性的闸。
    """
    target = _normalize_for_compare(text)
    if len(target) < 8:
        return ""
    for previous in recent:
        candidate = _normalize_for_compare(previous)
        if not candidate:
            continue
        if (
            _shares_opening(target, candidate)
            or SequenceMatcher(None, target, candidate).ratio() >= ratio
            or _shares_span(target, candidate)
        ):
            return previous
    return ""


def _normalize_for_compare(text: str) -> str:
    """去掉标点与空白，只留文字本身（换行、句号、波浪号不该影响相似度）。"""
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


CMD_RESET = "/reset"
CMD_HELP = "/help"
CMD_STYLE = "/style"
CMD_MEMORY = "/memory"

# ``/style`` / ``/memory`` 的重学参数（顺手认几个英文/口语写法，写错也不报错，当查看处理）
_RESET_ARGS = frozenset({"reset", "clear", "forget", "忘掉", "重学"})

IMAGE_REPLY = "图片我暂时还看不懂……博士，能用文字和我说说吗？"
RESET_REPLY = "好，之前聊的都先放下了。博士，我们重新开始吧。"
STYLE_RESET_REPLY = "好，这个群说话的方式我当作没学过，从现在重新开始。"
STYLE_PRIVATE_REPLY = "群风格只在群里学。私聊是博士和我两个人的地方，不用跟着谁说话。"
MEMORY_RESET_REPLY = "好，这个群的记忆我当作没记过，从现在重新攒。"
MEMORY_PRIVATE_REPLY = "群记忆只在群里用。私聊里我记住的是博士和我两个人的对话。"
MEMORY_ADMIN_REPLY = "只有群管理员能让我忘掉群记忆——那是大家共同的记录，不能谁都能一键抹掉。"
MEMORY_DISABLED_REPLY = "群记忆是关着的（config.yaml 的 groupkb.enabled），我什么都没记。"
HELP_REPLY = (
    "博士，我能帮你查这些：\n"
    "・干员的基础资料、技能、培养材料、模组、皮肤\n"
    "・材料、关卡掉落、敌人数据\n"
    "・公开招募的 tag 组合\n"
    "・名词表、集成战略的藏品与剧目\n\n"
    "直接问就好，比如「银灰精二需要什么材料」「H12-4 掉什么」。\n"
    "命令：/reset 清空当前对话记忆，/style 看我在这个群学到了什么"
    "（/style reset 忘掉重学），/memory 看我在这个群记住了什么"
    "（/memory reset 忘掉），/help 再看一遍这段。"
)


class SessionGate:
    """按会话键串行化（同一会话排队，跨会话并行）。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._refs: dict[str, int] = {}

    @asynccontextmanager
    async def enter(self, key: str, wait_s: float) -> AsyncIterator[None]:
        """获取会话执行权；等待超时抛 ``SessionBusy``。"""
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._refs[key] = self._refs.get(key, 0) + 1

        acquired = False
        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=max(0.0, float(wait_s)))
                acquired = True
            except TimeoutError as exc:
                raise SessionBusy(f"会话排队超时（key={key} wait_s={wait_s}）") from exc
            yield
        finally:
            if acquired:
                lock.release()
            self._release_ref(key)

    def _release_ref(self, key: str) -> None:
        """引用计数归零时移除锁，避免会话键无限增长。"""
        remaining = self._refs.get(key, 1) - 1
        if remaining <= 0:
            self._refs.pop(key, None)
            lock = self._locks.get(key)
            if lock is not None and not lock.locked():
                self._locks.pop(key, None)
        else:
            self._refs[key] = remaining

    def active_keys(self) -> int:
        """当前持有/等待锁的会话数（调试用）。"""
        return len(self._locks)


def _agent_model(agent: Any) -> str:
    """日志里的模型名；假 Agent（测试）没有 ``llm_cfg`` 时不影响主流程。"""
    cfg = getattr(agent, "llm_cfg", None)
    return str(getattr(cfg, "model", "") or "-")


class ConcurrencyLimiter:
    """全局并发闸门（保护上游，不保护上下文顺序）。

    为什么需要它：amiyabot 的 ``create_package_task`` 对每条消息
    ``asyncio.create_task``（见 ``adapters/tencent/qqGuild/__init__.py``），
    框架层面**没有任何并发上限**。不在这里兜住，一波刷屏就会等量放大成并发的
    MCP 连接（run-scoped，每条消息一次 initialize 握手）与 LLM 请求，
    直接打满上游配额——而 LLM 侧的 429 会连带把每条回复都降级成错误文案。

    与 :class:`SessionGate` 的分工：``SessionGate`` 保证**同一会话**串行
    （上下文不能交错），本类保证**全局**不超过 N 个（保护上游）。

    **顺序必须是「先会话锁、后全局槽位」**，不能反过来。反过来的后果很具体：
    一个用户连发 8 条消息，8 个任务都先抢到全局槽位，其中 7 个卡在同一个会话锁上
    空转——全局槽位被一个人占满，其他所有会话都收到「人有点多」。
    按正确顺序，卡在会话锁上的人不占全局资源，影响范围始终限于他自己的后续消息。
    """

    # 等待上限的下界：0 在 asyncio.wait_for 里等于「永远不成功」（协程还没被驱动
    # 就超时了），而用户写 0 的意图是「不排队，满了直接拒」，所以取一个极小的正数。
    _MIN_WAIT_S = 0.01

    def __init__(self, max_concurrent: int = 8, wait_s: float = 3.0) -> None:
        self._max = max(1, int(max_concurrent))
        self._wait_s = max(self._MIN_WAIT_S, float(wait_s))
        self._semaphore = asyncio.Semaphore(self._max)
        self._active = 0
        self._waiting = 0

    @property
    def limit(self) -> int:
        """配置的并发上限。"""
        return self._max

    @property
    def active(self) -> int:
        """当前占用槽位的任务数。"""
        return self._active

    @property
    def waiting(self) -> int:
        """当前在等槽位的任务数。"""
        return self._waiting

    @property
    def saturated(self) -> bool:
        """是否已满（供日志与测试判定）。"""
        return self._active >= self._max

    @asynccontextmanager
    async def enter(self) -> AsyncIterator[None]:
        """占用一个全局槽位；等待超过 ``wait_s`` 抛 :class:`ServiceBusy`。

        抛异常时**不占用槽位**（``finally`` 只减等待计数），因此调用方无需补偿。
        """
        # 取局部引用：``reconfigure`` 会换掉 ``_semaphore``，释放必须回到当初
        # acquire 的那个对象上，否则新信号量会凭空多出许可。
        semaphore = self._semaphore
        self._waiting += 1
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=self._wait_s)
        except TimeoutError as exc:
            raise ServiceBusy(wait_s=self._wait_s) from exc
        finally:
            self._waiting -= 1

        self._active += 1
        try:
            yield
        finally:
            self._active -= 1
            semaphore.release()

    def reconfigure(self, max_concurrent: int | None = None, wait_s: float | None = None) -> None:
        """运行中改上限与等待时间（配置热重载用）。

        新信号量的初值要扣掉当前占用：在跑的那批任务结束时 release 的是新对象，
        按 ``N - active`` 起步才能最终收敛到 ``N``。已经挂在旧信号量上等待的任务
        仍从旧对象拿许可，最多在切换那一刻多跑几个，不会卡死。
        """
        if max_concurrent is not None:
            self._max = max(1, int(max_concurrent))
            self._semaphore = asyncio.Semaphore(max(0, self._max - self._active))
        if wait_s is not None:
            self._wait_s = max(self._MIN_WAIT_S, float(wait_s))

