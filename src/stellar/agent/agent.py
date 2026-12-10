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
from stellar.config import AgentConfig, BehaviorConfig, LLMConfig
from stellar.core import wire
from stellar.core.contracts import (
    BUILTIN_TOOL_SERVERS,
    GROUP_TUNE_TOOL_SERVER,
    SYSTEM_TOOL_SERVER,
    WEB_TOOL_SERVER,
    ChatMessage,
    EffortProfile,
    ImagePrefetcher,
    LLMClient,
    LLMResponse,
    ToolCall,
    ToolProvider,
    ToolSpec,
    TraceSink,
)
from stellar.core.errors import LLMError, LLMTimeout, MCPUnavailable
from stellar.core.journal import (
    ANSWER_LIMIT,
    BLOCK_LIMIT,
    MESSAGE_LIMIT,
    REASONING_LIMIT,
    RESULT_LIMIT,
    SYSTEM_LIMIT,
    clip,
)
from stellar.core.journal import emit as _emit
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
    # 这次调用的原始报文（MCP 是 JSON-RPC 级：地址/方法/参数/结果）
    wire: dict[str, Any] = field(default_factory=dict)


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
    # 这次调用的原始 HTTP 报文（URL / 状态 / 头 / 体，凭据已打码）
    wire: dict[str, Any] = field(default_factory=dict)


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
        wire=dict(getattr(response, "wire", None) or {}),
    )


def _dump_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """拍一份消息快照给控制台：图片只留长度，正文按 :data:`MESSAGE_LIMIT` 截断。

    data URL 动辄几十万字符，整份存进去会把一条记录撑到兆级；模型读到的本来就是图本身，
    这里留一个长度标记足够核对「图有没有挂上去」。
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        images = [
            f"〔data URL {len(str(item))} 字符〕" if str(item).startswith("data:") else str(item)
            for item in (message.images or [])
        ]
        out.append(
            {
                "role": message.role,
                "chars": len(message.content or ""),
                "content": clip(message.content or "", MESSAGE_LIMIT),
                "tool_calls": [
                    {"name": call.name, "arguments": call.arguments} for call in (message.tool_calls or [])
                ],
                "tool_call_id": message.tool_call_id or "",
                "name": message.name or "",
                "images": images,
                "reasoning_chars": len(message.reasoning or ""),
            }
        )
    return out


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
    # 最后一次请求实际发出去的消息（含工具回填）：控制台据此核对「模型到底看到了什么」
    messages: list[dict[str, Any]] = field(default_factory=list)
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
    messages: list[dict[str, Any]] = field(default_factory=list)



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
        behavior_cfg: BehaviorConfig | None = None,
        voice_ok: bool | None = None,
        trace: TraceSink | None = None,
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
            trace: 链路打点出口（控制台的回复记录）。为空表示不记。

        Returns:
            ``AgentResult``；即使工具不可用或超时也返回可读文本。
        """
        log = get_logger(session_key, stage="llm")
        agent_cfg = behavior_cfg.agent if behavior_cfg is not None else self.cfg
        prefetch_images = behavior_cfg.media.prefetch_images if behavior_cfg is not None else True
        result_max_chars = int(agent_cfg.tool_result_max_chars)
        started = time.monotonic()
        deadline = started + max(1.0, float(agent_cfg.total_timeout_s))
        records: list[ToolCallRecord] = []
        # 这次运行的轨迹：最终由 _finalize 盖进 AgentResult，控制台的回复记录据此还原
        state = _RunState(session_key=session_key, started=started, mode=mode)

        if mode == "join":
            # 接话轮从不使用工具，跳过外部会话握手与 list_tools 往返。
            registry = ToolRegistry([], {})
            return await self._run_with_registry(
                registry=registry,
                llm_tools=[],
                kb_ok=False,
                web_ok=False,
                expense_ok=False,
                group_tune_ok=False,
                session_key=session_key,
                user_text=user_text,
                history=history,
                images=images,
                mode=mode,
                style=style,
                group_memory=group_memory,
                group_context=group_context,
                speak=speak,
                voice_ok=voice_ok,
                sticker_block=sticker_block,
                behavior_cfg=behavior_cfg,
                agent_cfg=agent_cfg,
                prefetch_images=prefetch_images,
                result_max_chars=result_max_chars,
                deadline=deadline,
                records=records,
                state=state,
                trace=trace,
            )

        async with self.provider.open_sessions() as sessions:
            registry = await ToolRegistry.build(sessions, self.server_timeouts)
            tools = registry.llm_tools()
            # kb_ok 只看「除内置工具之外还有没有工具」：搜索/系统工具可用不代表知识库数据查得到。
            available = registry.servers()
            original_names = {orig for _, orig in registry.describe().values()}
            kb_ok = bool(available - BUILTIN_TOOL_SERVERS)
            web_ok = WEB_TOOL_SERVER in available
            expense_ok = SYSTEM_TOOL_SERVER in available or "query_expenses" in original_names
            group_tune_ok = (
                GROUP_TUNE_TOOL_SERVER in available
                or "get_group_speaking_profile" in original_names
                or "set_group_speaking_profile" in original_names
            )
            state.tools, state.servers = len(tools), sorted(available)
            state.kb_ok, state.web_ok = kb_ok, web_ok
            _emit(
                trace,
                "agent",
                "tools",
                summary=f"工具 {len(tools)} 个 · 服务 {len(available)} 个 · kb={'on' if kb_ok else 'off'}",
                data={
                    "mode": mode,
                    "declared": len(tools),
                    "available": len(tools),
                    "servers": sorted(available),
                    "kb_ok": kb_ok,
                    "web_ok": web_ok,
                },
            )
            if kb_ok:
                log.info(
                    f"tools ready count={len(tools)} servers={len(available)} "
                    f"web={'on' if web_ok else 'off'}"
                )
            elif web_ok:
                log.warning("no kb tool, running in web_only mode")
            else:
                log.warning("no tool available, running in kb_unavailable mode")

            return await self._run_with_registry(
                registry=registry,
                llm_tools=tools,
                kb_ok=kb_ok,
                web_ok=web_ok,
                expense_ok=expense_ok,
                group_tune_ok=group_tune_ok,
                session_key=session_key,
                user_text=user_text,
                history=history,
                images=images,
                mode=mode,
                style=style,
                group_memory=group_memory,
                group_context=group_context,
                speak=speak,
                voice_ok=voice_ok,
                sticker_block=sticker_block,
                behavior_cfg=behavior_cfg,
                agent_cfg=agent_cfg,
                prefetch_images=prefetch_images,
                result_max_chars=result_max_chars,
                deadline=deadline,
                records=records,
                state=state,
                trace=trace,
            )

    async def _run_with_registry(
        self,
        *,
        registry: ToolRegistry,
        llm_tools: list[ToolSpec],
        kb_ok: bool,
        web_ok: bool,
        expense_ok: bool,
        group_tune_ok: bool,
        session_key: str,
        user_text: str,
        history: Sequence[ChatMessage],
        images: Sequence[str],
        mode: str,
        style: str | None,
        group_memory: str | None,
        group_context: str | None,
        speak: bool,
        voice_ok: bool,
        sticker_block: str | None,
        behavior_cfg: BehaviorConfig | None,
        agent_cfg: AgentConfig,
        prefetch_images: bool,
        result_max_chars: int,
        deadline: float,
        records: list[ToolCallRecord],
        state: _RunState,
        trace: TraceSink | None,
    ) -> AgentResult:
        """拿好本轮工具视图后运行多轮模型/工具循环。"""
        log = get_logger(session_key, stage="llm")
        rounds = 0
        sent_count = 0
        parts = self.prompt.system(
            kb_ok=kb_ok,
            mode=mode,
            style=style,
            group_memory=group_memory,
            group_context=group_context,
            web_ok=web_ok,
            expense_ok=expense_ok,
            group_tune_ok=group_tune_ok,
            speak=speak,
            sticker_block=sticker_block,
            cfg=behavior_cfg,
            voice_ok=voice_ok,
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
        state.messages = _dump_messages(messages)
        _emit(
            trace,
            "prompt",
            "built",
            summary=f"系统 {len(parts.system)} 字 · 本轮 {len(parts.turn)} 字 · 历史 {len(history)} 条",
            data={
                "system": clip(parts.system, SYSTEM_LIMIT),
                "turn": clip(parts.turn, BLOCK_LIMIT),
                "full_chars": len(parts.full),
                "system_chars": len(parts.system),
                "turn_chars": len(parts.turn),
                "history": len(history),
                "images": len(images),
                "speak": speak,
                "mode": mode,
            },
        )
        max_rounds = max(1, int(agent_cfg.max_tool_rounds))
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
            snapshot = _dump_messages(messages)
            state.messages = snapshot
            _emit(
                trace,
                "llm",
                "request",
                summary=f"第 {current_round} 轮 → 模型 · 消息 {len(snapshot)} 条 · 预算 {budget:.1f}s",
                data={
                    "round": current_round,
                    "stage": "round",
                    "budget_s": round(budget, 2),
                    "total": len(snapshot),
                    "added": len(snapshot) - sent_count if len(snapshot) > sent_count else 0,
                    # 只展开本轮新增：首轮是完整输入，之后是 assistant 的回复与工具回填
                    "new": snapshot[sent_count:],
                    "tools": len(llm_tools),
                    # 这一轮会打到的地址：客户端不做这个约定时留空，不猜
                    "url": str(getattr(self.llm, "request_target", "") or ""),
                    "endpoint": str(getattr(self.llm, "base_url_label", "") or ""),
                    "effort": {
                        "thinking": effort.thinking,
                        "reasoning_effort": effort.reasoning_effort,
                    },
                },
            )
            sent_count = len(snapshot)
            try:
                response = await asyncio.wait_for(
                    self.llm.complete(messages, llm_tools, timeout_s=budget, effort=effort),
                    timeout=budget + 1,
                )
            except (TimeoutError, LLMTimeout) as exc:
                log.warning(f"llm timeout round={current_round} budget={budget:.1f}s err={type(exc).__name__}")
                _emit(
                    trace,
                    "llm",
                    "error",
                    summary=f"第 {current_round} 轮超时（预算 {budget:.1f}s）",
                    level="error",
                    data={
                        "round": current_round,
                        "kind": "timeout",
                        "budget_s": round(budget, 2),
                        "http": wire.wire_of(exc),
                    },
                )
                return self._degrade(
                    state,
                    text="",
                    rounds=rounds,
                    records=records,
                    reason="llm_timeout",
                )
            except LLMError as exc:
                log.error(f"llm error round={current_round} err={type(exc).__name__}: {exc}")
                _emit(
                    trace,
                    "llm",
                    "error",
                    summary=f"第 {current_round} 轮失败 {type(exc).__name__}：{clip(str(exc), 240)}",
                    level="error",
                    data={
                        "round": current_round,
                        "kind": "llm_error",
                        "error": type(exc).__name__,
                        "message": clip(str(exc), 1000),
                        "http": wire.wire_of(exc),
                    },
                )
                return self._degrade(
                    state,
                    text="",
                    rounds=rounds,
                    records=records,
                    reason="llm_error",
                )
            except Exception as exc:  # 兜底，绝不让裸异常逃出 Agent
                log.error(f"llm unexpected error round={current_round} err={type(exc).__name__}: {exc}")
                _emit(
                    trace,
                    "llm",
                    "error",
                    summary=f"第 {current_round} 轮异常 {type(exc).__name__}：{clip(str(exc), 240)}",
                    level="error",
                    data={
                        "round": current_round,
                        "kind": "unexpected",
                        "error": type(exc).__name__,
                        "message": clip(str(exc), 1000),
                        "http": wire.wire_of(exc),
                    },
                )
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
            http = dict(getattr(response, "wire", None) or {})
            http_status = (http.get("response") or {}).get("status")
            _emit(
                trace,
                "llm",
                "response",
                summary=(
                    f"第 {current_round} 轮 ← 模型 {llm_ms}ms · HTTP {http_status or '-'} · "
                    f"finish={response.finish_reason or '-'} · "
                    f"正文 {len(response.text or '')} 字 · 工具 {len(response.tool_calls)} 个"
                ),
                level="warn" if not response.text and not response.tool_calls else "info",
                data={
                    "round": current_round,
                    "stage": "round",
                    "ms": llm_ms,
                    "finish_reason": response.finish_reason or "",
                    "model": response.model,
                    "endpoint": response.endpoint,
                    "attempts": response.attempts,
                    "text": clip(response.text or "", ANSWER_LIMIT),
                    "reasoning": clip(response.reasoning or "", REASONING_LIMIT),
                    "tool_calls": [
                        {"name": call.name, "arguments": call.arguments} for call in response.tool_calls
                    ],
                    "usage": usage,
                    "request": dict(response.request),
                    # 原始 HTTP：URL / 状态 / 头 / 体（凭据已打码）
                    "http": http,
                },
            )

            if not response.tool_calls:
                raw_text = (response.text or "").strip()
                if mode == "join":
                    # 主动接话：「没有话说」是合法结果，不走工具探测故不做 kb_unavailable 静音。
                    return self._finalize(
                        state,
                        AgentResult(
                            text=raw_text,
                            rounds=rounds,
                            tool_calls=records,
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
                    self._exec(
                        registry,
                        call,
                        deadline,
                        records,
                        current_round,
                        session_key,
                        trace,
                        prefetch=prefetch_images,
                        max_chars=result_max_chars,
                    )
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
            summary_messages = list(messages) + [SUMMARY_HINT]
            state.messages = _dump_messages(summary_messages)
            _emit(
                trace,
                "llm",
                "request",
                summary=f"汇总 → 模型 · 消息 {len(summary_messages)} 条 · 预算 {summary_budget:.1f}s",
                data={
                    "round": rounds,
                    "stage": "summary",
                    "budget_s": round(summary_budget, 2),
                    "total": len(summary_messages),
                    "added": 1,
                    "new": state.messages[-1:],
                    "tools": 0,
                    "url": str(getattr(self.llm, "request_target", "") or ""),
                    "endpoint": str(getattr(self.llm, "base_url_label", "") or ""),
                    "effort": {"thinking": "disabled", "reasoning_effort": None},
                },
            )
            final = await asyncio.wait_for(
                self.llm.complete(
                    summary_messages,
                    [],
                    timeout_s=summary_budget,
                    # 汇总只是把已有结果组织成话术，不需要再想一遍；
                    # 走到这里时预算通常已经见底，思考会把最后的机会也吃掉。
                    effort=EffortProfile(thinking="disabled"),
                ),
                timeout=summary_budget + 1,
            )
            summary_ms = int((time.monotonic() - summary_started) * 1000)
            state.llm_calls.append(
                _call_record(final, round_no=rounds, ms=summary_ms, stage="summary")
            )
            summary_http = dict(getattr(final, "wire", None) or {})
            summary_status = (summary_http.get("response") or {}).get("status")
            _emit(
                trace,
                "llm",
                "response",
                summary=(
                    f"汇总 ← 模型 {summary_ms}ms · HTTP {summary_status or '-'} · "
                    f"finish={final.finish_reason or '-'} · 正文 {len(final.text or '')} 字"
                ),
                data={
                    "round": rounds,
                    "stage": "summary",
                    "ms": summary_ms,
                    "finish_reason": final.finish_reason or "",
                    "model": final.model,
                    "endpoint": final.endpoint,
                    "attempts": final.attempts,
                    "text": clip(final.text or "", ANSWER_LIMIT),
                    "reasoning": clip(final.reasoning or "", REASONING_LIMIT),
                    "tool_calls": [],
                    "usage": final.usage or {},
                    "request": dict(final.request),
                    "http": summary_http,
                },
            )
            text = (final.text or "").strip()
        except Exception as exc:  # 汇总失败就沉默，不补「没整理完」的道歉句
            log.warning(f"summary failed err={type(exc).__name__}: {exc}")
            _emit(
                trace,
                "llm",
                "summary_failed",
                summary=f"汇总失败 {type(exc).__name__}：{clip(str(exc), 300)}",
                level="warn",
                data={"error": type(exc).__name__, "message": clip(str(exc), 1000)},
            )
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
        trace: TraceSink | None = None,
        *,
        prefetch: bool = True,
        max_chars: int | None = None,
    ) -> str:
        """执行一次工具调用，返回要回填给模型的文本（永不抛异常）。"""
        log = get_logger(session_key, stage="tool")
        started = time.monotonic()

        _emit(
            trace,
            "tool",
            "call",
            summary=f"第 {current_round} 轮 请求 {call.name}",
            data={"round": current_round, "tool": call.name, "arguments": call.arguments},
        )

        def finish(
            text: str,
            *,
            ok: bool,
            server: str,
            original: str,
            elapsed: int,
            error: str = "",
            chars: int = 0,
            preview: str = "",
            model_input: str = "",
            call_wire: dict[str, Any] | None = None,
        ) -> str:
            """记一条 ToolCallRecord + 一个事件；五个分支共用，避免形状各自走样。"""
            records.append(
                ToolCallRecord(
                    round=current_round,
                    llm_name=call.name,
                    server=server,
                    original_name=original,
                    ok=ok,
                    ms=elapsed,
                    chars=chars,
                    error=error or None,
                    arguments=dict(call.arguments),
                    preview=preview,
                    wire=dict(call_wire or {}),
                )
            )
            _emit(
                trace,
                "tool",
                "result",
                summary=(
                    f"{original} @ {server} {'成功' if ok else '失败'} · {elapsed}ms · {chars} 字"
                    f"{f' · {error}' if error else ''}"
                ),
                level="info" if ok else "warn",
                data={
                    "round": current_round,
                    "tool": call.name,
                    "server": server,
                    "original": original,
                    "ok": ok,
                    "ms": elapsed,
                    "chars": chars,
                    "error": error,
                    "arguments": call.arguments,
                    # 回填给模型的原文（已按 tool_result_max_chars 瘦身）：
                    # 排障要看的不是工具返回了什么，而是模型最终读到了什么。
                    "model_input": model_input,
                    "raw_preview": preview,
                    # 原始报文：MCP 是地址/方法/参数/结果
                    "wire": dict(call_wire or {}),
                },
            )
            return text

        resolved: ResolvedTool | None = registry.resolve(call.name)
        if resolved is None:
            log.warning(f"unknown tool llm_name={call.name} round={current_round}")
            return finish(
                UNKNOWN_TOOL_TEMPLATE.format(name=call.name),
                ok=False,
                server="-",
                original=call.name,
                elapsed=0,
                error="unknown_tool",
            )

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
        except TimeoutError as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            log.warning(
                f"tool={call.name} server={resolved.server} timeout timeout_s={timeout_s:.1f} ms={elapsed}"
            )
            return finish(
                TOOL_TIMEOUT_TEXT,
                ok=False,
                server=resolved.server,
                original=resolved.original_name,
                elapsed=elapsed,
                error="timeout",
                call_wire=wire.wire_of(exc),
            )
        except MCPUnavailable as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            log.error(f"tool={call.name} server={resolved.server} unavailable err={exc} ms={elapsed}")
            return finish(
                TOOL_UNAVAILABLE_TEXT,
                ok=False,
                server=resolved.server,
                original=resolved.original_name,
                elapsed=elapsed,
                error="mcp_unavailable",
                call_wire=wire.wire_of(exc),
            )
        except Exception as exc:  # 兜底
            elapsed = int((time.monotonic() - started) * 1000)
            log.error(f"tool={call.name} server={resolved.server} failed err={type(exc).__name__}: {exc}")
            return finish(
                TOOL_FAILED_TEMPLATE.format(name=type(exc).__name__),
                ok=False,
                server=resolved.server,
                original=resolved.original_name,
                elapsed=elapsed,
                error=type(exc).__name__,
                call_wire=wire.wire_of(exc),
            )

        elapsed = int((time.monotonic() - started) * 1000)
        raw_text = result.text or ""

        if result.is_error:
            log.warning(
                f"tool={call.name} server={resolved.server} ms={elapsed} ok=False chars={len(raw_text)}"
            )
            detail = raw_text[:500]
            return finish(
                f"{TOOL_ERROR_PREFIX}{detail}".strip(),
                ok=False,
                server=resolved.server,
                original=resolved.original_name,
                elapsed=elapsed,
                error="tool_error",
                chars=len(raw_text),
                preview=clip(raw_text, RESULT_LIMIT),
                model_input=f"{TOOL_ERROR_PREFIX}{detail}".strip(),
                call_wire=result.wire,
            )

        # 图片预热：MCP 的卡片图是按需渲染的，现在发起就能和后面这次 LLM 生成重叠，
        # 发图时直接吃热缓存。
        if prefetch:
            self._prefetch(raw_text)

        text = self._truncate(raw_text, max_chars=max_chars)
        log.info(f"tool={call.name} server={resolved.server} ms={elapsed} ok=True chars={len(raw_text)}")
        return finish(
            text,
            ok=True,
            server=resolved.server,
            original=resolved.original_name,
            elapsed=elapsed,
            chars=len(raw_text),
            preview=clip(raw_text, RESULT_LIMIT),
            model_input=text,
            call_wire=result.wire,
        )

    def _prefetch(self, text: str) -> None:
        """把工具结果交给图片预热器；预热失败/未配置一律忽略（绝不能影响主循环）。"""
        if self.prefetcher is None or not text:
            return
        try:
            self.prefetcher.prefetch_text(text)
        except Exception as exc:  # 预热是锦上添花
            get_logger(stage="image").debug(f"prefetch skipped err={type(exc).__name__}: {exc}")

    def _truncate(self, text: str, *, max_chars: int | None = None) -> str:
        """工具结果瘦身：头 70% + 截断标记 + 尾 30%。"""
        limit = int(self.cfg.tool_result_max_chars if max_chars is None else max_chars)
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
        result.messages = list(state.messages)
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
