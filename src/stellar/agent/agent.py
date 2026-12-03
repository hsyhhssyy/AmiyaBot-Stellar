"""Agent 循环：LLM → 工具 → 回填 → 再决策，含三层超时与全量兜底。

三层超时：
1. 单次 LLM 调用：``llm.timeout_s``；
2. 单次工具调用：``mcp.servers[].timeout_ms``，且不超过整轮剩余预算；
3. 整轮：``agent.total_timeout_s``（每轮开始前检查剩余预算）。

降级矩阵见 ``_exec``：未知工具 / 工具超时 / 连接中断 / 工具报错 / 结果过大 / 其它异常，
一律回填一段占位文本，**绝不把异常抛到 Agent 之外**。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from stellar.agent.prompt import PromptBuilder
from stellar.agent.tools import ResolvedTool, ToolRegistry
from stellar.config import AgentConfig, LLMConfig
from stellar.core.contracts import (
    SYSTEM_TOOL_SERVER,
    WEB_TOOL_SERVER,
    ChatMessage,
    EffortProfile,
    ImagePrefetcher,
    LLMClient,
    LLMResponse,
    ToolCall,
    ToolProvider,
)
from stellar.core.errors import LLMError, LLMTimeout, MCPUnavailable
from stellar.core.journal import RESULT_LIMIT, clip
from stellar.core.logging import get_logger

# 工具结果回填时的占位文本
UNKNOWN_TOOL_TEMPLATE = "[未知工具: {name}]"
TOOL_TIMEOUT_TEXT = "[工具调用超时，可换个说法重问]"
TOOL_UNAVAILABLE_TEXT = "[知识库连接中断，请稍后再试]"
TOOL_ERROR_PREFIX = "[工具返回错误] "
TOOL_FAILED_TEMPLATE = "[工具执行失败: {name}]"
TRUNCATE_TEMPLATE = "…（已截断 {removed} 字）…"

# 轮数用尽后追加的「不要再调工具」提示
SUMMARY_HINT = ChatMessage(
    role="system",
    content=(
        "不要再调用任何工具。请仅根据上面的对话与工具结果，用简体中文直接给出最终回答；"
        "信息不足时说明缺什么，不要编造数据。"
    ),
)

_TRUNCATE_HEAD_RATIO = 0.7
_MIN_TOOL_TIMEOUT_S = 1.0


@dataclass
class ToolCallRecord:
    """一次工具调用的观测记录。

    ``arguments`` 与 ``preview`` 只给控制台的回复记录看：出问题时第一个要回答的
    问题是「模型到底传了什么参数、拿回了什么」，光有 ``chars`` 答不了。
    """

    round: int
    llm_name: str
    server: str
    original_name: str
    ok: bool
    ms: int
    chars: int
    error: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    preview: str = ""


@dataclass
class LLMCallRecord:
    """一次 LLM 调用的观测记录（按轮次累计，控制台按行展示）。"""

    round: int
    ms: int
    finish_reason: str = ""
    text_chars: int = 0
    reasoning_chars: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # 前缀缓存命中量（端点不给就是 0）：它是「提示词前缀稳不稳」的唯一直接证据
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # ``summary`` 是轮数用尽后的纯文本汇总调用；它不属于任何一轮工具循环，
    # 但同样计费，记录里必须能看见。
    stage: str = "round"
    # 接口调用本身：模型（带图可能切视觉模型）、端点、实际请求次数与采样参数
    model: str = ""
    endpoint: str = ""
    attempts: int = 0
    request: dict[str, Any] = field(default_factory=dict)
    # 响应预览：这一轮说了什么、想了什么、要了哪些工具
    text: str = ""
    reasoning: str = ""
    requested_tools: list[str] = field(default_factory=list)


def _call_record(response: LLMResponse, *, round_no: int, ms: int, stage: str = "round") -> LLMCallRecord:
    """把一次接口调用的请求与响应压成记录（截断交给写入记录的一侧）。"""
    usage = response.usage or {}
    return LLMCallRecord(
        round=round_no,
        stage=stage,
        ms=ms,
        finish_reason=response.finish_reason or "",
        text_chars=len(response.text or ""),
        reasoning_chars=len(response.reasoning or ""),
        tool_calls=len(response.tool_calls),
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
        cache_hit_tokens=int(usage.get("cache_hit_tokens") or 0),
        cache_miss_tokens=int(usage.get("cache_miss_tokens") or 0),
        model=response.model,
        endpoint=response.endpoint,
        attempts=response.attempts,
        request=dict(response.request),
        text=response.text or "",
        reasoning=response.reasoning or "",
        requested_tools=[call.name for call in response.tool_calls],
    )


@dataclass
class AgentResult:
    """Agent 一次运行的产物。

    除最终文本外，还带上这次运行的**轨迹**（轮次、LLM 调用、工具调用、系统提示词），
    控制台的回复记录靠它回答「为什么会这样回」。
    """

    text: str
    rounds: int = 0
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    degraded: bool = False  # True => 已降级（超时/超轮次/工具不可用）
    reason: str | None = None
    mode: str = "answer"
    llm_calls: list[LLMCallRecord] = field(default_factory=list)
    system_prompt: str = ""
    tools: int = 0
    servers: list[str] = field(default_factory=list)
    kb_ok: bool = True
    web_ok: bool = False
    total_ms: int = 0


@dataclass
class _RunState:
    """一次运行内的可变状态：最终由 ``_finalize`` 盖进 ``AgentResult``。"""

    session_key: str
    started: float
    mode: str
    system: str = ""
    tools: int = 0
    servers: list[str] = field(default_factory=list)
    kb_ok: bool = False
    web_ok: bool = False
    llm_calls: list[LLMCallRecord] = field(default_factory=list)



@dataclass
class AgentRunRecord:
    """一次运行的汇总日志载荷（SUMMARY 行）。"""

    session_key: str
    rounds: int
    tool_calls: list[ToolCallRecord]
    total_ms: int
    degraded: bool
    reason: str | None
    kb_ok: bool


class Agent:
    """工具调用型 Agent。"""

    def __init__(
        self,
        llm: LLMClient,
        provider: ToolProvider,
        prompt: PromptBuilder,
        cfg: AgentConfig,
        llm_cfg: LLMConfig,
        server_timeouts: dict[str, float] | None = None,
        prefetcher: ImagePrefetcher | None = None,
    ) -> None:
        self.llm = llm
        self.provider = provider
        self.prompt = prompt
        self.cfg = cfg
        self.llm_cfg = llm_cfg
        self.server_timeouts: dict[str, float] = dict(server_timeouts or {})
        # 工具结果里带图时提前暖缓存：卡片图按需渲染，等到发图再拉会串行等待
        self.prefetcher = prefetcher

    async def run(
        self,
        *,
        session_key: str,
        user_text: str,
        history: Sequence[ChatMessage],
        images: Sequence[str] = (),
        mode: str = "answer",
        style: str | None = None,
        group_memory: str | None = None,
        group_context: str | None = None,
        speak: bool = False,
        sticker_block: str | None = None,
    ) -> AgentResult:
        """执行一轮完整的 Agent 循环。

        Args:
            session_key: 会话键（仅用于日志关联）。
            user_text: 本轮用户输入（只有图片时可为空串）。
            history: 已裁剪的历史消息（不含 system）。
            images: 本轮图片的 data URL 列表；只挂本轮，不进历史。
            mode: ``answer``（被点名/私聊）或 ``join``（主动接话）。后者不注入
                「没查到」兜底文案——主动开口时「没有话说」是合法结果。
            style: 该群的风格块（``StyleLearner.block``）；None 表示不注入。
            group_memory: 该群的记忆块（``GroupKnowledge.block``）；None 表示不注入。
            group_context: 该群最近几分钟的聊天记录（``build_group_context``）；
                None（私聊、或群里刚安静下来）时不注入。被点名时必须给——
                否则「省流一下」这种话它只能反问「省流什么」。
            speak: 这条回复会被合成语音念出来（用户是用语音说的）。为 True 时
                注入「写成能顺口念的句子」的约束——分点符号、括号、URL 念不出来。
            sticker_block: 本轮的群表情候选菜单。

        Returns:
            ``AgentResult``；即使工具不可用或超时也返回可读文本。
        """
        log = get_logger(session_key, stage="llm")
        started = time.monotonic()
        deadline = started + max(1.0, float(self.cfg.total_timeout_s))
        records: list[ToolCallRecord] = []
        rounds = 0
        # 这次运行的轨迹：最终由 _finalize 盖进 AgentResult，控制台的回复记录据此还原
        state = _RunState(session_key=session_key, started=started, mode=mode)

        async with self.provider.open_sessions() as sessions:
            registry = await ToolRegistry.build(sessions, self.server_timeouts)
            tools = registry.llm_tools()
            # kb_ok 只看「除内置 web 工具之外还有没有工具」：搜索能用不代表干员数据查得到。
            # 两者必须分开，否则知识库挂了会让模型以为数据仍可核实（或反过来）。
            available = registry.servers()
            kb_ok = bool(available - {WEB_TOOL_SERVER, SYSTEM_TOOL_SERVER})
            web_ok = WEB_TOOL_SERVER in available
            state.tools, state.servers = len(tools), sorted(available)
            state.kb_ok, state.web_ok = kb_ok, web_ok
            if kb_ok:
                log.info(
                    f"tools ready count={len(tools)} servers={len(available)} "
                    f"web={'on' if web_ok else 'off'}"
                )
            elif web_ok:
                log.warning("no kb tool, running in web_only mode")
            else:
                log.warning("no tool available, running in kb_unavailable mode")

            parts = self.prompt.system(
                kb_ok=kb_ok,
                mode=mode,
                style=style,
                group_memory=group_memory,
                group_context=group_context,
                web_ok=web_ok,
                expense_ok=SYSTEM_TOOL_SERVER in available,
                speak=speak,
                sticker_block=sticker_block,
            )
            # 快照存合并后的整份提示词：控制台要看的是一整段，消息边界不是它关心的
            state.system = parts.full
            messages = self.prompt.turn_messages(
                system=parts.system,
                turn=parts.turn,
                history=history,
                user_text=user_text,
                images=images,
            )
            max_rounds = max(1, int(self.cfg.max_tool_rounds))
            # 思考档位按场景取一次：主动接话（join）可以用 join_* 覆盖成更低档，
            # 不必和问答共用一套强度（接话只有 ambient.budget_s 的预算）。
            effort = self.llm_cfg.effort_for(mode)

            for current_round in range(1, max_rounds + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 1:
                    log.warning(f"agent budget exhausted round={current_round} remaining={remaining:.2f}s")
                    return self._degrade(
                        state,
                        text="",
                        rounds=rounds,
                        records=records,
                        reason="agent_timeout",
                    )

                rounds = current_round
                llm_started = time.monotonic()
                budget = max(_MIN_TOOL_TIMEOUT_S, min(float(self.llm_cfg.timeout_s), remaining))
                try:
                    response = await asyncio.wait_for(
                        self.llm.complete(messages, tools, timeout_s=budget, effort=effort),
                        timeout=budget + 1,
                    )
                except (TimeoutError, LLMTimeout) as exc:
                    log.warning(f"llm timeout round={current_round} budget={budget:.1f}s err={type(exc).__name__}")
                    return self._degrade(
                        state,
                        text="",
                        rounds=rounds,
                        records=records,
                        reason="llm_timeout",
                    )
                except LLMError as exc:
                    log.error(f"llm error round={current_round} err={type(exc).__name__}: {exc}")
                    return self._degrade(
                        state,
                        text="",
                        rounds=rounds,
                        records=records,
                        reason="llm_error",
                    )
                except Exception as exc:  # 兜底，绝不让裸异常逃出 Agent
                    log.error(f"llm unexpected error round={current_round} err={type(exc).__name__}: {exc}")
                    return self._degrade(
                        state,
                        text="",
                        rounds=rounds,
                        records=records,
                        reason=f"llm_error:{type(exc).__name__}",
                    )

                llm_ms = int((time.monotonic() - llm_started) * 1000)
                state.llm_calls.append(_call_record(response, round_no=current_round, ms=llm_ms))
                usage = response.usage or {}
                log.info(
                    f"llm round={current_round} ms={llm_ms} "
                    f"tool_calls={len(response.tool_calls)} chars={len(response.text or '')} "
                    f"cache_hit={usage.get('cache_hit_tokens', 0)} prompt={usage.get('prompt_tokens', 0)}"
                )

                if not response.tool_calls:
                    raw_text = (response.text or "").strip()
                    if mode == "join":
                        # 主动接话：「没有话说」是合法结果，不要塞兜底文案进群。
                        # 知识库不可用时也返回空串（由上层静默），避免自曝「连不上」。
                        return self._finalize(
                            state,
                            AgentResult(
                                text=raw_text if kb_ok else "",
                                rounds=rounds,
                                tool_calls=records,
                                degraded=not kb_ok,
                                reason=None if kb_ok else "kb_unavailable",
                            ),
                        )
                    # 模型没说话就是没话说：不补「我没查到」这类兜底句，
                    # 空文本由上层直接静默（连图都没有就不发消息）。
                    if kb_ok:
                        return self._finalize(
                            state,
                            AgentResult(text=raw_text, rounds=rounds, tool_calls=records),
                        )
                    # 知识库断了只记 degraded（排障/指标要看得出），回复内容照旧，
                    # 不追加「信息可能不完整」——那只是让机器人一直在抱歉。
                    return self._degrade(
                        state,
                        text=raw_text,
                        rounds=rounds,
                        records=records,
                        reason="kb_unavailable",
                    )

                messages.append(
                    ChatMessage(
                        role="assistant",
                        content=response.text or "",
                        tool_calls=list(response.tool_calls),
                        # 思考模式下这一轮的 reasoning 必须原样回传，缺了会被服务端 400
                        reasoning=response.reasoning,
                    )
                )

                # 同一轮的多个工具调用并行执行；_exec 内部已吞掉全部异常
                outcomes = await asyncio.gather(
                    *[
                        self._exec(registry, call, deadline, records, current_round, session_key)
                        for call in response.tool_calls
                    ],
                    return_exceptions=True,
                )
                for call, outcome in zip(response.tool_calls, outcomes, strict=True):
                    if isinstance(outcome, BaseException):
                        text = TOOL_FAILED_TEMPLATE.format(name=type(outcome).__name__)
                        records.append(
                            ToolCallRecord(
                                round=current_round,
                                llm_name=call.name,
                                server="-",
                                original_name=call.name,
                                ok=False,
                                ms=0,
                                chars=0,
                                error=type(outcome).__name__,
                                arguments=dict(call.arguments),
                            )
                        )
                    else:
                        text = outcome
                    messages.append(
                        ChatMessage(
                            role="tool",
                            content=text,
                            tool_call_id=call.id,
                            name=call.name,
                        )
                    )

            # 轮数用尽：再要一次纯文本汇总（不带 tools，避免模型继续要工具）
            summary_budget = max(
                5.0,
                min(float(self.llm_cfg.timeout_s), max(1.0, deadline - time.monotonic())),
            )
            try:
                summary_started = time.monotonic()
                final = await asyncio.wait_for(
                    self.llm.complete(
                        list(messages) + [SUMMARY_HINT],
                        [],
                        timeout_s=summary_budget,
                        # 汇总只是把已有结果组织成话术，不需要再想一遍；
                        # 走到这里时预算通常已经见底，思考会把最后的机会也吃掉。
                        effort=EffortProfile(thinking="disabled"),
                    ),
                    timeout=summary_budget + 1,
                )
                state.llm_calls.append(
                    _call_record(
                        final,
                        round_no=rounds,
                        ms=int((time.monotonic() - summary_started) * 1000),
                        stage="summary",
                    )
                )
                text = (final.text or "").strip()
            except Exception as exc:  # 汇总失败就沉默，不补「没整理完」的道歉句
                log.warning(f"summary failed err={type(exc).__name__}: {exc}")
                text = ""

            return self._degrade(
                state,
                text=text,
                rounds=rounds,
                records=records,
                reason="rounds_exhausted",
            )

    # ---------- 工具执行与兜底 ----------

    async def _exec(
        self,
        registry: ToolRegistry,
        call: ToolCall,
        deadline: float,
        records: list[ToolCallRecord],
        current_round: int,
        session_key: str,
    ) -> str:
        """执行一次工具调用，返回要回填给模型的文本（永不抛异常）。"""
        log = get_logger(session_key, stage="tool")
        started = time.monotonic()

        resolved: ResolvedTool | None = registry.resolve(call.name)
        if resolved is None:
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server="-",
                    original_name=call.name,
                    ok=False,
                    ms=0,
                    chars=0,
                    error="unknown_tool",
                    arguments=dict(call.arguments),
                )
            )
            log.warning(f"unknown tool llm_name={call.name} round={current_round}")
            return UNKNOWN_TOOL_TEMPLATE.format(name=call.name)

        remaining = deadline - time.monotonic()
        timeout_s = max(
            _MIN_TOOL_TIMEOUT_S,
            min(float(resolved.timeout_s), remaining if remaining > 0 else _MIN_TOOL_TIMEOUT_S),
        )

        try:
            result = await asyncio.wait_for(
                resolved.session.call(resolved.original_name, dict(call.arguments), timeout_s=timeout_s),
                timeout=timeout_s + 1,
            )
        except TimeoutError:
            elapsed = int((time.monotonic() - started) * 1000)
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server=resolved.server,
                    original_name=resolved.original_name,
                    arguments=dict(call.arguments),
                    ok=False,
                    ms=elapsed,
                    chars=0,
                    error="timeout",
                )
            )
            log.warning(
                f"tool={call.name} server={resolved.server} timeout timeout_s={timeout_s:.1f} ms={elapsed}"
            )
            return TOOL_TIMEOUT_TEXT
        except MCPUnavailable as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server=resolved.server,
                    original_name=resolved.original_name,
                    arguments=dict(call.arguments),
                    ok=False,
                    ms=elapsed,
                    chars=0,
                    error="mcp_unavailable",
                )
            )
            log.error(f"tool={call.name} server={resolved.server} unavailable err={exc} ms={elapsed}")
            return TOOL_UNAVAILABLE_TEXT
        except Exception as exc:  # 兜底
            elapsed = int((time.monotonic() - started) * 1000)
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server=resolved.server,
                    original_name=resolved.original_name,
                    arguments=dict(call.arguments),
                    ok=False,
                    ms=elapsed,
                    chars=0,
                    error=type(exc).__name__,
                )
            )
            log.error(f"tool={call.name} server={resolved.server} failed err={type(exc).__name__}: {exc}")
            return TOOL_FAILED_TEMPLATE.format(name=type(exc).__name__)

        elapsed = int((time.monotonic() - started) * 1000)
        raw_text = result.text or ""

        if result.is_error:
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server=resolved.server,
                    original_name=resolved.original_name,
                    arguments=dict(call.arguments),
                    ok=False,
                    ms=elapsed,
                    chars=len(raw_text),
                    error="tool_error",
                    preview=clip(raw_text, RESULT_LIMIT),
                )
            )
            log.warning(
                f"tool={call.name} server={resolved.server} ms={elapsed} ok=False chars={len(raw_text)}"
            )
            detail = raw_text[:500]
            return f"{TOOL_ERROR_PREFIX}{detail}".strip()

        # 图片预热：MCP 的卡片图是按需渲染的，现在发起就能和后面这次 LLM 生成重叠，
        # 发图时直接吃热缓存。
        self._prefetch(raw_text)

        text = self._truncate(raw_text)
        records.append(
            ToolCallRecord(
                round=current_round,
                llm_name=call.name,
                server=resolved.server,
                original_name=resolved.original_name,
                ok=True,
                ms=elapsed,
                chars=len(raw_text),
                preview=clip(raw_text, RESULT_LIMIT),
            )
        )
        log.info(f"tool={call.name} server={resolved.server} ms={elapsed} ok=True chars={len(raw_text)}")
        return text

    def _prefetch(self, text: str) -> None:
        """把工具结果交给图片预热器；预热失败/未配置一律忽略（绝不能影响主循环）。"""
        if self.prefetcher is None or not text:
            return
        try:
            self.prefetcher.prefetch_text(text)
        except Exception as exc:  # 预热是锦上添花
            get_logger(stage="image").debug(f"prefetch skipped err={type(exc).__name__}: {exc}")

    def _truncate(self, text: str) -> str:
        """工具结果瘦身：头 70% + 截断标记 + 尾 30%。"""
        limit = int(self.cfg.tool_result_max_chars)
        if limit <= 0 or len(text) <= limit:
            return text

        head_len = max(1, int(limit * _TRUNCATE_HEAD_RATIO))
        tail_len = max(1, limit - head_len)
        removed = len(text) - head_len - tail_len
        return f"{text[:head_len]}{TRUNCATE_TEMPLATE.format(removed=removed)}{text[-tail_len:]}"

    # ---------- 汇总日志 ----------

    def _finalize(self, state: _RunState, result: AgentResult) -> AgentResult:
        """把运行轨迹盖进结果、输出一条 SUMMARY 行，然后原样返回。"""
        result.mode = state.mode
        result.llm_calls = list(state.llm_calls)
        result.system_prompt = state.system
        result.tools = state.tools
        result.servers = list(state.servers)
        result.kb_ok = state.kb_ok
        result.web_ok = state.web_ok
        result.total_ms = int((time.monotonic() - state.started) * 1000)

        record = AgentRunRecord(
            session_key=state.session_key,
            rounds=result.rounds,
            tool_calls=list(result.tool_calls),
            total_ms=result.total_ms,
            degraded=result.degraded,
            reason=result.reason,
            kb_ok=state.kb_ok,
        )
        tool_names = ",".join(item.llm_name for item in record.tool_calls) or "-"
        get_logger(state.session_key, stage="agent").info(
            f"run done rounds={record.rounds} tools={tool_names} total_ms={record.total_ms} "
            f"degraded={record.degraded} reason={record.reason or '-'} kb_ok={record.kb_ok}"
        )
        return result

    def _degrade(
        self,
        state: _RunState,
        *,
        text: str,
        rounds: int,
        records: list[ToolCallRecord],
        reason: str,
    ) -> AgentResult:
        """构造「已降级」结果并打 SUMMARY 行（超时/超轮次/知识库不可用共用）。"""
        return self._finalize(
            state,
            AgentResult(
                text=text,
                rounds=rounds,
                tool_calls=records,
                degraded=True,
                reason=reason,
            ),
        )


__all__ = [
    "SUMMARY_HINT",
    "TOOL_ERROR_PREFIX",
    "TOOL_TIMEOUT_TEXT",
    "TOOL_UNAVAILABLE_TEXT",
    "UNKNOWN_TOOL_TEMPLATE",
    "Agent",
    "AgentResult",
    "AgentRunRecord",
    "LLMCallRecord",
    "ToolCallRecord",
]
