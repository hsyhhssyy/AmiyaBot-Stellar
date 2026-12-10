"""灰区判官：本地分已经放行，但「这句是不是在跟别人说话」还拿不准时的一次确认。

定位（别和接话模型搞混）：

- 本地 ``score_join`` 判的是**有没有可接的东西**（问句、带图、领域词）；
- 判官判的是**这句话该不该由它来接**（在跟谁说话、是不是多人接力）；
- 接话模型判的是**说什么**。

三层分开的理由：让同一个模型既决定「要不要说」又决定「说什么」，
它就会过度负责——每条消息都能编出一句反应。判官只做二分类，输出一个词。

降级约定：``confirm`` 返回 ``None`` 表示「无法判断」，调用方必须按**放行**处理。
超时、额度用完、返回格式不认识都走这条路：判官是锦上添花，它挂了不能让机器人变哑巴。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

from stellar.config import AmbientConfig
from stellar.conversation.ambient import (
    AmbientEntry,
    ParticipationDecision,
    format_transcript,
)
from stellar.core.billing import billing_scope
from stellar.core.contracts import ChatMessage, LLMClient, TraceSink
from stellar.core.journal import ANSWER_LIMIT, TEXT_LIMIT, clip, emit
from stellar.core.logging import get_logger

# 判官看到的语境比接话模型少一点：它只需要判断「在跟谁说话」，
# 不需要完整上下文，省下的 token 直接反映在延迟上。
_JUDGE_TRANSCRIPT_CHARS = 1200
# 机器人自己的话最多引用两条、每条截这么长——它只需要知道自己刚才开过口
_JUDGE_SELF_CHARS = 80


@runtime_checkable
class Judge(Protocol):
    """一次「该不该接」的确认。

    三态返回值是契约的一部分：``True`` 明确该接、``False`` 明确不该接、
    ``None`` 无法判断（调用方放行）。
    """

    async def confirm(
        self,
        group_id: str,
        messages: Sequence[AmbientEntry],
        decision: ParticipationDecision,
        *,
        trace: TraceSink | None = None,
    ) -> bool | None:
        """返回判定结果；实现方自己负责超时，不允许把异常抛给调用方。

        ``trace`` 是链路打点出口（控制台的回复记录）：判官是接话链上唯一一次
        额外的模型调用，它的提示词与返回必须留下——否则「为什么这句没接」查不清。
        """
        ...


def parse_verdict(text: str) -> bool | None:
    """把判官的回复解析成三态。

    只认开头一小段：模型偶尔会带解释（「不接，他们在互相聊」），
    但**只输出一个词**是提示词的要求，超出格式一律按无法判断处理。
    """
    head = (text or "").strip().lower()[:16]
    if not head:
        return None
    # 「不接」必须先判：它包含「接」
    if "不接" in head or "不该接" in head or "别接" in head:
        return False
    if "接" in head:
        return True
    if head.startswith(("yes", "true", "speak")):
        return True
    if head.startswith(("no", "false", "silent", "stay")):
        return False
    return None


def build_judge_prompt(
    messages: Sequence[AmbientEntry],
    decision: ParticipationDecision,
    *,
    names: Sequence[str],
) -> str:
    """构造判官提示词：称呼 + 它最近说过什么 + 记录 + 要判的那句。

    「群友怎么称呼它」和「它刚才说过什么」两项缺一不可：
    前者决定「阿米娅」是在叫它还是在聊角色，后者决定「那你说呢」是不是在接它的话。
    平台不会把机器人自己的消息推送回来，这两项只能由调用方注入。
    """
    call_names = " / ".join(name for name in names if name) or "机器人"
    spoke = [
        entry.ctx.text.strip()[:_JUDGE_SELF_CHARS]
        for entry in messages
        if entry.is_self and (entry.ctx.text or "").strip()
    ]
    recent = "；".join(spoke[-2:]) or "（还没说过话）"
    transcript = format_transcript(messages, max_chars=_JUDGE_TRANSCRIPT_CHARS)
    return (
        "你是群聊机器人的发言判官。只看这一轮该不该开口，不要写任何回复内容。\n\n"
        f"群友怎么称呼它：{call_names}\n"
        f"它最近说过：{recent}\n\n"
        f"群聊记录（从旧到新）：\n{transcript}\n\n"
        f"要判的是这一句：{decision.focus_text}\n\n"
        "规则：\n"
        "1. 这句在对机器人说话，或者在问一个人人可答的问题 → 接；\n"
        "2. 这句在跟别人聊，或几个人正在互相接话 → 不接；\n"
        "3. 拿不准 → 接。\n"
        "只输出一个词：「接」或「不接」。不要解释，不要标点。"
    )


class LLMJudge:
    """用主模型做二分类（一次短补全，不带工具、不带历史、不注入人设）。

    不复用 Agent 的理由：Agent 那一层要做工具装配、历史裁剪、人设注入，
    对「只输出一个词」的任务全是浪费，还会把延迟推到超出接话预算。
    """

    def __init__(
        self,
        llm: LLMClient,
        cfg: AmbientConfig,
        *,
        names: Sequence[str],
        cfg_of: Callable[[str], AmbientConfig] | None = None,
    ) -> None:
        self._llm = llm
        self._cfg = cfg
        self._names = list(names)
        # 分群覆盖：称呼与超时按群取，判官提示词里写错名字会直接判错人
        self._cfg_of = cfg_of

    def _cfg_for(self, group_id: str) -> AmbientConfig:
        if self._cfg_of is None:
            return self._cfg
        try:
            return self._cfg_of(group_id)
        except Exception:  # 覆盖读失败按全局值判，判官不能因此不工作
            return self._cfg

    async def confirm(
        self,
        group_id: str,
        messages: Sequence[AmbientEntry],
        decision: ParticipationDecision,
        *,
        trace: TraceSink | None = None,
    ) -> bool | None:
        log = get_logger(f"ambient:{group_id}", stage="judge")
        cfg = self._cfg_for(group_id)
        names = list(cfg.names) or self._names
        prompt = build_judge_prompt(messages, decision, names=names)
        timeout_s = max(0.5, float(cfg.judge_timeout_s))
        emit(
            trace,
            "judge",
            "request",
            summary=f"判官请求 · 提示词 {len(prompt)} 字 · 窗口 {len(messages)} 条 · 超时 {timeout_s:g}s",
            data={
                "prompt": clip(prompt, TEXT_LIMIT),
                "names": names,
                "messages": len(messages),
                "timeout_s": timeout_s,
                "focus": clip(decision.focus_text, TEXT_LIMIT),
                "score": round(float(decision.score), 3),
                "effective": round(float(decision.confidence), 3),
            },
        )
        started = time.monotonic()
        try:
            with billing_scope("group", group_id, "judge"):
                response = await self._llm.complete(
                    [ChatMessage(role="user", content=prompt)],
                    [],
                    # 不传 effort：判官只需要一个词，思考档位留给服务端默认，
                    # 避免在不支持该字段的兼容实现上多一个 400。
                    timeout_s=timeout_s,
                )
        except Exception as exc:  # 判官失败必须降级放行
            log.warning(f"judge call failed err={type(exc).__name__}: {exc}")
            emit(
                trace,
                "judge",
                "error",
                summary=f"判官失败 {type(exc).__name__}，按放行处理",
                level="warn",
                data={
                    "error": type(exc).__name__,
                    "message": clip(str(exc), 1000),
                    "ms": int((time.monotonic() - started) * 1000),
                    "fallback": "pass",
                },
            )
            return None

        ms = int((time.monotonic() - started) * 1000)
        raw = response.text or ""
        verdict = parse_verdict(raw)
        label = "接" if verdict is True else "不接" if verdict is False else "无法判断（放行）"
        http = dict(getattr(response, "wire", None) or {})
        status = (http.get("response") or {}).get("status")
        emit(
            trace,
            "judge",
            "response",
            summary=f"判官判定：{label} · HTTP {status or '-'} · {ms}ms · 原文 {len(raw)} 字",
            level="warn" if verdict is None else "info",
            data={
                "verdict": verdict,
                "label": label,
                "text": clip(raw, ANSWER_LIMIT),
                "ms": ms,
                "model": response.model,
                "endpoint": response.endpoint,
                "attempts": response.attempts,
                "usage": response.usage or {},
                "request": dict(response.request),
                "http": http,
            },
        )
        if verdict is None:
            log.warning(f"judge verdict unparsed text={raw[:20]!r}")
        return verdict


__all__ = [
    "Judge",
    "LLMJudge",
    "build_judge_prompt",
    "parse_verdict",
]
