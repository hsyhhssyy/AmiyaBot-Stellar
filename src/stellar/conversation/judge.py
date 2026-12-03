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

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from stellar.config import AmbientConfig
from stellar.conversation.ambient import (
    AmbientEntry,
    ParticipationDecision,
    format_transcript,
)
from stellar.core.billing import billing_scope
from stellar.core.contracts import ChatMessage, LLMClient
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
    ) -> bool | None:
        """返回判定结果；实现方自己负责超时，不允许把异常抛给调用方。"""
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
    ) -> None:
        self._llm = llm
        self._cfg = cfg
        self._names = list(names)

    async def confirm(
        self,
        group_id: str,
        messages: Sequence[AmbientEntry],
        decision: ParticipationDecision,
    ) -> bool | None:
        log = get_logger(f"ambient:{group_id}", stage="judge")
        prompt = build_judge_prompt(messages, decision, names=self._names)
        try:
            with billing_scope("group", group_id, "judge"):
                response = await self._llm.complete(
                    [ChatMessage(role="user", content=prompt)],
                    [],
                    # 不传 effort：判官只需要一个词，思考档位留给服务端默认，
                    # 避免在不支持该字段的兼容实现上多一个 400。
                    timeout_s=max(0.5, float(self._cfg.judge_timeout_s)),
                )
        except Exception as exc:  # 判官失败必须降级放行
            log.warning(f"judge call failed err={type(exc).__name__}: {exc}")
            return None

        verdict = parse_verdict(response.text or "")
        if verdict is None:
            log.warning(f"judge verdict unparsed text={(response.text or '')[:20]!r}")
        return verdict


__all__ = [
    "Judge",
    "LLMJudge",
    "build_judge_prompt",
    "parse_verdict",
]
