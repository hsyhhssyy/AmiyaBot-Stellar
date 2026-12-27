"""Pipeline 旁听与主动接话路径 Mixin。"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Sequence
from typing import Any

from stellar.agent.prompt import build_group_context, build_join_prompt
from stellar.config import AmbientConfig, ImageConfig
from stellar.conversation.ambient import AmbientEntry, ParticipationDecision, format_transcript
from stellar.conversation.pipeline_helpers import (
    _REPEAT_WINDOW_S,
    _agent_model,
    _drop_silent_lines,
    _finish,
    _inbound_payload,
    _is_silent_answer,
    _join_focus,
    _note_step,
    _preview,
    _repeat_of_self,
    _soft_trim,
    _strip_leading_narration,
    _trace_sink,
    _worth_ambient_record,
)
from stellar.conversation.reply import (
    extract_choices,
    extract_images,
    extract_sticker,
    extract_voice_flag,
    strip_role_prefixes,
)
from stellar.core.contracts import STICKER_ONLY_TEXT, RequestContext
from stellar.core.journal import (
    ANSWER_LIMIT,
    BLOCK_LIMIT,
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    MODE_JOIN,
    MODE_SKIP,
    STATUS_ERROR,
    STATUS_SKIPPED,
    TEXT_LIMIT,
    clip,
    event,
    short_urls,
)
from stellar.core.logging import get_logger

_GROUP_BUSY = "群会话占用"


class _PipelineAmbientMixin:
    """封装主动接话、旁听落盘记录与本群最近发言上下文拼装。"""

    async def handle_ambient(
        self,
        ctx: RequestContext,
        decision: ParticipationDecision,
        transcript: Sequence[AmbientEntry],
    ) -> str | None:
        """主动接话：短、不 @、失败静默（``AmbientWatcher`` 的回调）。

        返回**实际发出去的文本**（没发就返回 ``None``）。调用方拿它写回旁听缓冲，
        这样下一句「打过了」才判得出是「在回我」，模型也能看到自己刚才问了什么。

        与 :meth:`handle` 的差异不只是文案：

        - **不进 SessionGate**：主动插话排到队尾只会更迟到，那还不如不说；
        - **不写用户级记忆**：旁听到的内容属于群，不能污染私聊上下文
          （否则用户会在私聊里发现它「知道」自己没说过的事）；
        - **任何失败都只记日志**：群里没人期待这句，报错只会显得坏掉。
        """
        if self.group_busy and self.group_busy(ctx):
            return None
        started = time.monotonic()
        rec = self.journal.begin(ctx, mode=MODE_JOIN, origin="ambient") if self.journal is not None else None
        if rec is not None:
            # 主动接话也是「机器人说的一句话」，聊天记录里同样要能点开它的链路
            ctx.reply_record_id = str(rec.get("id") or "")
            self._write_verdict(rec, ctx, decision, transcript)
        try:
            return await self._join(ctx, decision, transcript, rec)
        finally:
            if self.journal is not None:
                ms = int((time.monotonic() - started) * 1000)
                _finish(rec, mode=MODE_JOIN, ms=ms)
                self.journal.commit(rec, ms=ms)

    def note_ambient_skip(
        self,
        ctx: RequestContext,
        decision: ParticipationDecision,
        transcript: Sequence[AmbientEntry],
    ) -> None:
        """判定为「不开口」也留一条记录：这是「为什么没接话」的唯一证据。

        低分闲聊不落记录——它每个话轮都有，记下来只会把真正的高分回合淹掉；
        日志里仍有那一行 ``silent reason=...``。值得占一条时间线的是：
        判官看过的、本地分已过线却被频率闸拦下的、以及分数接近阈值的判定。
        """
        journal = self.journal
        if journal is None or not journal.enabled:
            return
        detail = decision.detail or {}
        if not _worth_ambient_record(decision, detail):
            return
        started = time.monotonic()
        rec = journal.begin(ctx, mode=MODE_SKIP, origin="ambient")
        if rec is None:
            return
        try:
            self._write_verdict(rec, ctx, decision, transcript)
            judge = detail.get("judge") or {}
            # 记录主体是窗口最后一条，判定评的可能是更早的 focus：两处都要写清楚
            note = f"未开口：{decision.reason} · 评的是「{clip(decision.focus_text, 40)}」"
            if detail.get("observe_only"):
                note += "（observe_only：只判定不发言）"
            observing = detail.get("observing")
            if isinstance(observing, dict) and observing.get("target"):
                note += f"（观察期暂停：{observing.get('seen', 0)}/{observing['target']}）"
            if judge:
                note += f"（判官：{judge.get('label') or '—'}）"
            self._mark(rec, MODE_SKIP, STATUS_SKIPPED, note)
        finally:
            elapsed = int(detail.get("evaluate_ms") or (time.monotonic() - started) * 1000)
            _finish(rec, mode=MODE_SKIP, ms=elapsed)
            journal.commit(rec, ms=elapsed)

    def _write_verdict(
        self,
        rec: dict[str, Any],
        ctx: RequestContext,
        decision: ParticipationDecision,
        transcript: Sequence[AmbientEntry],
    ) -> None:
        """把「这轮为什么开口 / 为什么憋住」写进链路；开口与沉默共用一份形状。"""
        detail = dict(decision.detail or {})
        judge_events = detail.pop("judge_events", None) or []
        rec["trigger"] = {
            **rec["trigger"],
            "origin": "ambient",
            "action": decision.action,
            "reason": decision.reason,
            "confidence": round(float(decision.confidence), 3),
            "score": round(float(decision.score), 3),
            "willingness": round(float(decision.willingness), 3),
            "reply_chain": decision.reply_chain,
            "focus": clip(decision.focus_text, 300),
            "judge": "needed" if decision.needs_judge else "",
            "transcript": len(transcript),
        }
        event(
            rec,
            "recv",
            "inbound",
            summary=f"旁听到 · {ctx.channel} · {len(ctx.text or '')} 字 · {ctx.nickname or ctx.user_id}",
            data=_inbound_payload(ctx),
        )
        event(
            rec,
            "gate",
            "decision",
            summary=(
                f"参与判定 {decision.action} · {decision.reason} · 分数 {decision.score:.2f} · "
                f"置信 {decision.confidence:.2f} · 意愿 {decision.willingness:.2f}"
                + (f" · 判官 {detail['judge'].get('label')}" if detail.get("judge") else "")
            ),
            level=LEVEL_INFO if decision.should_speak else LEVEL_DEBUG,
            data={
                "action": decision.action,
                "reason": decision.reason,
                "score": round(float(decision.score), 3),
                "confidence": round(float(decision.confidence), 3),
                "willingness": round(float(decision.willingness), 3),
                "reply_chain": decision.reply_chain,
                "needs_judge": bool(decision.needs_judge),
                "focus": clip(decision.focus_text, TEXT_LIMIT),
                # 完整判定明细：分项得分、阈值、配额/冷却/参与率快照、evaluate_ms
                **detail,
            },
        )
        rendered = format_transcript(transcript)
        event(
            rec,
            "recv",
            "transcript",
            summary=f"旁听窗口 {len(transcript)} 条 · {len(rendered)} 字",
            data={
                "count": len(transcript),
                "entries": [
                    {
                        "is_self": bool(entry.is_self),
                        "name": entry.name,
                        "chars": len(entry.ctx.text or ""),
                        "text": clip(entry.ctx.text or "", 800),
                    }
                    for entry in list(transcript)[:40]
                ],
                "rendered": clip(rendered, BLOCK_LIMIT),
            },
        )
        for item in judge_events:
            event(
                rec,
                str(item.get("stage") or "judge"),
                str(item.get("name") or "event"),
                summary=str(item.get("summary") or ""),
                level=str(item.get("level") or LEVEL_INFO),
                data=item.get("data"),
            )

    async def _join(
        self,
        ctx: RequestContext,
        decision: ParticipationDecision,
        transcript: Sequence[AmbientEntry],
        rec: dict[str, Any] | None,
    ) -> str | None:
        """主动接话的实际流程（``rec`` 为空表示这个部署没开记录）。"""
        key = f"ambient:{ctx.channel_id or ctx.session_key}"
        log = get_logger(key, stage="ambient")
        started = time.monotonic()
        snap = self._group_snap(ctx)
        cfg = snap.ambient if snap is not None else self._ambient_for(ctx)
        image_cfg = snap.images if snap is not None else self.image_cfg
        tts_on = (snap.tts.enabled and self.tts is not None) if snap is not None else (self.tts is not None)
        tts_params = self._tts_params(snap)
        voice_prob = (
            max(0.0, min(1.0, float(snap.tts.proactive_voice_prob)))
            if snap is not None
            else self.voice_prob
        )
        budget = max(1.0, float(cfg.budget_s))

        # 先看图再说话：群里大半消息是图，不看图就只能接着字面胡说。
        # 抓图也算在接话预算里——超时的图不值得让整句话赶不上时机。
        images = await self._ambient_images(ctx, log, cfg=cfg, image_cfg=image_cfg)
        focus, trailing = _join_focus(decision, transcript)
        prompt = build_join_prompt(
            format_transcript(transcript, now=time.monotonic()),
            image_count=len(images),
            focus=focus,
            trailing=trailing,
        )
        remaining = max(1.0, budget - (time.monotonic() - started))
        if rec is not None:
            rec["inbound"]["image_count"] = len(images)
            rec["inbound"]["prompt"] = clip(prompt, TEXT_LIMIT)
        event(
            rec,
            "recv",
            "join_prompt",
            summary=(
                f"接话提示词 {len(prompt)} 字 · 窗口 {len(transcript)} 条 · 图 {len(images)} 张"
                + (f" · 锚点「{_preview(focus, 20)}」" if focus else "")
            ),
            data={
                "prompt": clip(prompt, TEXT_LIMIT),
                "transcript": len(transcript),
                "focus": clip(focus, TEXT_LIMIT),
                "images": len(images),
                "images_urls": short_urls(list(images)),
                "remaining_s": round(remaining, 2),
            },
        )

        style_block = self.style.block(ctx.channel_id) if self.style else None
        # 接话不带历史与群记忆，只注入风格块：记录里也照实写，别让人以为漏了
        self._fill_context(rec, [], style_block, None, None)
        routes = self._routes(ctx)
        route = routes[0]
        log.info(
            f"join start profile={route.name} model={_agent_model(route.agent)} "
            f"chain={'/'.join(item.name for item in routes)} budget={budget:g}s"
        )
        event(
            rec,
            "agent",
            "start",
            summary=f"进入接话 Agent · profile={route.name} · 预算 {budget:g}s",
            data={
                "profile": route.name,
                "chain": [item.name for item in routes],
                "model": _agent_model(route.agent),
                "budget_s": budget,
                "mode": "join",
            },
        )
        agent_started = time.monotonic()
        try:
            sticker_menu = await asyncio.wait_for(self._sticker_menu(ctx, ambient=True, snap=snap), timeout=remaining)
            remaining -= time.monotonic() - agent_started
            event(
                rec,
                "agent",
                "sticker_menu",
                summary=f"表情候选 {len((sticker_menu or ('', ()))[1])} 个",
                level=LEVEL_DEBUG,
                data={"candidates": len((sticker_menu or ("", ()))[1]), "remaining_s": round(remaining, 2)},
            )
            # 整条链共享同一份接话预算：切换档位不该多等一个 budget
            result, route = await asyncio.wait_for(
                self._run_agent(
                    routes,
                    billing_ctx=ctx,
                    sticker_group=ctx.channel_id,
                    sticker_menu=sticker_menu,
                    session_key=key,
                    user_text=prompt,
                    history=[],
                    images=images,
                    mode="join",
                    # 主动接话比问答更吃「像不像这个群的人」，风格块同样注入
                    style=style_block,
                    behavior_cfg=snap,
                    voice_ok=tts_on if snap is not None else None,
                    trace=_trace_sink(rec),
                ),
                timeout=remaining,
            )
        except TimeoutError:
            log.warning(f"join timeout budget={budget:.1f}s, stay silent")
            self._mark(rec, MODE_JOIN, STATUS_SKIPPED, f"接话超时：预算 {budget:.1f}s 用完")
            return
        except asyncio.CancelledError:
            self._mark(rec, MODE_JOIN, STATUS_SKIPPED, "接话被取消")
            raise
        except Exception as exc:  # 主动路径不允许抛给上层
            log.warning(f"join failed err={type(exc).__name__}: {exc}, stay silent")
            self._mark(rec, MODE_JOIN, STATUS_ERROR, f"接话失败：{type(exc).__name__}")
            if rec is not None:
                rec["error"] = {
                    "type": type(exc).__name__,
                    "stage": "ambient",
                    "message": clip(str(exc), 1000),
                    "user_text": "",
                }
                event(
                    rec,
                    "error",
                    "raised",
                    summary=f"接话失败 {type(exc).__name__}：{clip(str(exc), 200)}",
                    level=LEVEL_ERROR,
                    data={"type": type(exc).__name__, "stage": "ambient", "message": clip(str(exc), 1000)},
                )
            return
        self._stage(rec, "Agent", agent_started)
        self._fill_agent(rec, result)
        # 推理期间群里可能已经开局，生成完要再判一次。
        if self.group_busy and self.group_busy(ctx):
            self._mark(rec, MODE_JOIN, STATUS_SKIPPED, _GROUP_BUSY)
            return None

        answer = (result.text or "").strip()
        if rec is not None:
            rec["outbound"]["raw"] = clip(answer, ANSWER_LIMIT)
        event(
            rec,
            "post",
            "raw",
            summary=f"模型原文 {len(answer)} 字",
            data={"chars": len(answer), "text": clip(answer, ANSWER_LIMIT)},
        )
        # 接话不发工具图或按钮。截断前先剥图和标记，避免破坏末尾协议。
        before = answer
        answer, reply_images = extract_images(answer, 1)
        _note_step(rec, "剥图片链接", before, answer, images=len(reply_images), urls=short_urls(reply_images))
        before = answer
        answer, sticker_token = extract_sticker(answer)
        if sticker_token:
            _note_step(rec, "剥表情标记", before, answer, note=f"token={sticker_token}")
        before = answer
        answer, model_asked = extract_voice_flag(answer)
        if model_asked:
            _note_step(rec, "剥语音标记", before, answer, note="模型要求语音")
        before = answer
        answer, _ = extract_choices(answer, 0)
        if before != answer:
            _note_step(rec, "剥按钮", before, answer)
        before = answer
        answer = strip_role_prefixes(answer).strip()
        if before != answer:
            _note_step(rec, "剥角色前缀", before, answer)
        if sticker_menu and sticker_token and not answer and not reply_images and not model_asked:
            sticker = await self._send_sticker(ctx, sticker_token, result, only=True, ambient=True, rec=rec, snap=snap)
            if sticker is not None:
                self._out(rec, "", sticker=sticker)
                return STICKER_ONLY_TEXT
        before = answer
        answer = _drop_silent_lines(answer)
        if before != answer:
            _note_step(rec, "删沉默行", before, answer)
        if result.degraded or _is_silent_answer(answer):
            log.info(
                f"join skipped degraded={result.degraded} reason={result.reason or '-'} "
                f"chars={len(answer)} action={decision.action} preview={_preview(answer, 24)}"
            )
            self._mark(
                rec,
                MODE_JOIN,
                STATUS_SKIPPED,
                f"模型选择不发言（degraded={result.degraded} reason={result.reason or '-'}）",
            )
            if rec is not None:
                rec["outbound"]["text"] = clip(answer, ANSWER_LIMIT)
            return

        before = answer
        answer = _soft_trim(answer, max(1, int(cfg.reply_max_chars)))
        if before != answer:
            _note_step(rec, "按字数软截断", before, answer, limit=int(cfg.reply_max_chars))
        # 开头那段旁白不是要说的话：「（不接：他们在聊别的）不过我看过那部」只发后半句。
        # 旁白占满整条时上面已经判成沉默了，这里是「旁白 + 正文」的形态。
        before = answer
        answer = _strip_leading_narration(answer)
        if before != answer:
            _note_step(rec, "剥开头旁白", before, answer)
        if not answer:
            log.info("join skipped empty after narration strip")
            self._mark(rec, MODE_JOIN, STATUS_SKIPPED, "剥掉旁白后没有正文")
            return
        # 复读闸：同一句话换个开头再说一遍，比沉默更像机器。提示词已经要求看「（你）」
        # 的发言，这里再兜一层——模型对自己的上一句没有记忆，光靠提示词挡不住。
        repeated = self._repeat_of_own_speech(ctx, answer)
        if repeated:
            log.info(
                f"join skipped repeat chars={len(answer)} preview={_preview(answer, 30)} "
                f"earlier={_preview(repeated, 30)}"
            )
            self._mark(
                rec,
                MODE_JOIN,
                STATUS_SKIPPED,
                f"复读闸拦下：与自己最近说过的话过近（{_preview(repeated, 30)}）",
            )
            return
        # 主动接话按概率改成语音；发语音就不再补文字（同一句话说两遍很吵）
        if (
            voice_prob > 0
            and tts_on
            and ctx.channel == "group"
            and random.random() < voice_prob
        ):
            if await self._send_voice(ctx, answer, log, rec, params=tts_params, tts_on=tts_on):
                await self._mark_sticker_text(ctx)
                if rec is not None:
                    rec["outbound"]["voice_only"] = True
                log.info(
                    f"join sent voice action={decision.action} reason={decision.reason} "
                    f"chars={len(answer)} ms={int((time.monotonic() - started) * 1000)} "
                    f"preview={_preview(answer, 30)}"
                )
                return
            log.info("join voice failed, fallback to text")

        if not await self._send_text_reply(ctx, answer, stage="ambient"):
            self._mark(rec, MODE_JOIN, STATUS_ERROR, "发送接话失败")
            return
        self._out(rec, answer)
        event(
            rec,
            "send",
            "text",
            summary=f"接话已发 · {len(answer)} 字 · 不 @",
            data={"chars": len(answer), "at": False, "text": clip(answer, TEXT_LIMIT)},
        )
        # 发出去的正文也留一小段：`chars=` 只能说明「说了多少字」，判断不了「该不该说」，
        # 被拦下时记 preview、放行时反而不记，会把最需要回看的那一半藏起来。
        log.info(
            f"join sent action={decision.action} reason={decision.reason} "
            f"chars={len(answer)} ms={int((time.monotonic() - started) * 1000)} "
            f"preview={_preview(answer, 30)}"
        )
        # 回传实际发出去的内容：watcher 会把它写进旁听缓冲，下一句才判得出「是在回我」
        return answer

    def _repeat_of_own_speech(self, ctx: RequestContext, text: str) -> str:
        """这次接话是不是在复读自己最近说过的话（是则返回那一句，否则空串）。"""
        buffer = self.ambient_buffer
        group_id = ctx.channel_id or ""
        if buffer is None or not group_id:
            return ""
        return _repeat_of_self(text, buffer.recent_self(group_id, window_s=_REPEAT_WINDOW_S))


    def _ambient_for(self, ctx: RequestContext) -> AmbientConfig:
        """该群生效的接话参数；解析失败退回全局值，主链路不能因此出错。"""
        snap = self._group_snap(ctx)
        if snap is not None:
            return snap.ambient
        if self._ambient_cfg_of is None:
            return self.ambient_cfg
        try:
            return self._ambient_cfg_of(ctx.channel_id or "")
        except Exception:  # 覆盖文件损坏、并发写盘等
            return self.ambient_cfg

    def _group_context(
        self, ctx: RequestContext, *, ambient_cfg: AmbientConfig | None = None
    ) -> str | None:
        """该群最近几分钟的聊天记录，包成 system 块（私聊返回 None）。

        三条边界：

        1. 只取 ``ambient.context_window_s`` 内的条目——几小时前的话题是噪声，
           不是上下文，「省流一下」要的是刚才那几分钟；
        2. 字数由 ``ambient.context_chars`` 封顶，从最旧的开始丢（见 format_transcript）；
        3. 读的是旁听缓冲，不落盘、不写记忆——旁听内容不能污染个人记忆。
        """
        if self.ambient_buffer is None or ctx.channel != "group" or not ctx.channel_id:
            return None
        cfg = ambient_cfg or self._ambient_for(ctx)
        entries = self.ambient_buffer.recent_within(
            ctx.channel_id,
            window_s=float(cfg.context_window_s),
        )
        # 排除当前这条：网关在 handle 之前就把它写进缓冲了，
        # 不排除的话它会在群聊记录和用户消息里各出现一次。
        entries = [item for item in entries if item.ctx is not ctx]
        if not entries:
            return None
        transcript = format_transcript(entries, max_chars=int(cfg.context_chars))
        return build_group_context(transcript) or None

    def _remember_own_speech(
        self, ctx: RequestContext, text: str, *, ambient_cfg: AmbientConfig | None = None
    ) -> None:
        """把这次回复记进该群的旁听缓冲（仅群聊、失败静默）。

        为什么主链路也要记：机器人经 @/叫名字主链路说过的话，用户的回答走旁听。
        主链路不写缓冲的话，旁听侧不知道机器人说过那句话，「回我」判定不成立。
        """
        if self.ambient_buffer is None or ctx.channel != "group" or not ctx.channel_id:
            return
        name = (ambient_cfg or self._ambient_for(ctx)).names
        name = name[0] if name else "阿米娅"
        try:
            self.ambient_buffer.push_self(ctx.channel_id, text, name=name)
        except Exception as exc:  # 记缓冲失败绝不影响回复
            get_logger(ctx.session_key, stage="ambient").debug(
                f"remember own speech failed err={type(exc).__name__}: {exc}"
            )


    async def _ambient_images(
        self,
        ctx: RequestContext,
        log,
        *,
        cfg: AmbientConfig | None = None,
        image_cfg: ImageConfig | None = None,
    ) -> list[str]:
        """旁听窗口里的图（旧→新，最多 ``ambient.max_images`` 张）。

        和主链路只有一处不同：**并发抓**。主链路一两张图，慢一点无所谓；
        接话有硬预算，串行抓三张（每张一个 ``images.timeout_s``）会把整句话
        拖到时机之外，那还不如不看。
        """
        active_img = image_cfg or self.image_cfg
        if not active_img.enabled:
            return []
        if self.image_fetcher is None or self.ambient_buffer is None:
            return []

        active_ambient = cfg or self._ambient_for(ctx)
        limit = min(int(active_ambient.max_images), int(active_img.max_images))
        if limit <= 0:
            return []
        urls = self.ambient_buffer.recent_images(
            ctx.channel_id,
            limit=limit,
            window=int(active_ambient.image_window),
        )
        if not urls:
            return []

        timeout = max(2.0, float(active_img.timeout_s))
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(self.image_fetcher.fetch(url) for url in urls),
                    return_exceptions=True,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            log.warning(f"ambient images timeout urls={len(urls)} timeout={timeout:.1f}s")
            return []

        images = [item for item in results if isinstance(item, str)]
        if images:
            log.info(f"ambient images ready count={len(images)} urls={len(urls)}")
        else:
            log.warning(f"ambient images fetch failed urls={len(urls)}")
        return images

