"""群聊旁听调度器：收消息 → 入缓冲 → debounce → 判定 → 可选主动接话。"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

from stellar.config import AmbientConfig
from stellar.conversation.ambient_store import (
    AmbientBuffer,
    AmbientEntry,
    ParticipationDecision,
)
from stellar.core.contracts import RequestContext
from stellar.core.logging import get_logger

if TYPE_CHECKING:
    from stellar.conversation.ambient import ParticipationGate
    from stellar.conversation.control import GroupControl
    from stellar.conversation.judge import Judge

_JOIN_HARD_GRACE_S = 5.0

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
        group_busy: Callable[[RequestContext], bool] | None = None,
    ) -> None:
        self._buffer = buffer
        self._gate = gate
        self._cfg = cfg
        # 分群覆盖：debounce、最小窗口、观察模式和预算都按群取
        self._cfg_of = cfg_of
        self._seen_of = seen_of
        self._style_min_of = style_min_of
        self._group_busy = group_busy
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
        self._buffer.flush()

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

        # 定时器可能在开局之前已排队，群被接管后不再调用判官。
        if self._group_busy and self._group_busy(messages[-1].ctx):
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
        ambient_mod = sys.modules.get("stellar.conversation.ambient")
        grace_s = float(getattr(ambient_mod, "_JOIN_HARD_GRACE_S", _JOIN_HARD_GRACE_S))
        task = asyncio.create_task(self._on_join(ctx, decision, messages))
        grace = max(1.0, float(self._cfg_for(group_id).budget_s)) + grace_s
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



