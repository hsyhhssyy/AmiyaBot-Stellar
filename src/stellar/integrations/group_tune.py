"""本群发言倾向自调节内置工具：暴露 0–1 抽象档位，不直接暴露底层参数。

工具从 :func:`stellar.core.contracts.tool_context_now` 读取当前群标识与管理员身份，
禁止模型传入群 ID 或任意底层配置键；真正落盘复用 :class:`GroupConfigStore` 写入口。
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from stellar.config import AmbientConfig, GroupConfigConflictError, GroupConfigError, GroupConfigStore
from stellar.core.contracts import (
    GROUP_TUNE_TOOL_SERVER,
    MCPToolInfo,
    ToolResult,
    tool_context_now,
)
from stellar.core.logging import get_logger

_log = get_logger(stage="group_tune")

GET_PROFILE_TOOL = "get_group_speaking_profile"
SET_PROFILE_TOOL = "set_group_speaking_profile"
PROFILE_DIMENSIONS: tuple[str, ...] = ("proactive_level", "question_sensitivity", "followup_level")

_FEEDBACK_WINDOW_S = 1800.0
_HISTORY_LIMIT = 10

_DENIED = "当前会话未启用本群发言倾向调节。"
_BAD_ARGS = "参数不合法：请提供 0–1 的档位值或 reset=true，并附带简短原因。"

_GET_DESCRIPTION = (
    "查看当前群的发言倾向抽象档位（0.0 最低，0.5 默认，1.0 最高）及调节冷却状态。"
    "仅作用于当前群，调整前应先调用此工具。"
)
_SET_DESCRIPTION = (
    "调节当前群的发言倾向抽象档位（0.0 最低，1.0 最高），或传 reset=true 恢复默认。"
    "每次调用变化幅度受限且有冷却；非管理员反馈需多名群友一致意见。"
)

_GET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

_SET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "proactive_level": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "主动发言倾向（0 极少插话，0.5 默认，1 积极参与）。",
        },
        "question_sensitivity": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "响应问句/反问的倾向（0 忽略问句加分，0.5 默认，1 更敏感）。",
        },
        "followup_level": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "连续接话粘性（0 尽量少连击，0.5 默认，1 更愿连续接话）。",
        },
        "reset": {
            "type": "boolean",
            "description": "为 true 时撤销自动调节产生的参数组，恢复本群原有设定。",
        },
        "reason": {
            "type": "string",
            "description": "简短调整原因（例如：群友反馈最近插话太频繁）。",
        },
    },
    "required": ["reason"],
    "additionalProperties": False,
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return min(high, max(low, value))


def _piecewise_lerp(level: float, low: float, mid: float, high: float) -> float:
    x = _clamp(level)
    if x <= 0.5:
        return low + (mid - low) * (x / 0.5)
    return mid + (high - mid) * ((x - 0.5) / 0.5)


def _inv_piecewise(value: float, low: float, mid: float, high: float) -> float:
    if low > high:
        if value >= low:
            return 0.0
        if value <= high:
            return 1.0
        if value >= mid:
            return 0.5 * (low - value) / max(1e-9, low - mid)
        return 0.5 + 0.5 * (mid - value) / max(1e-9, mid - high)
    if value <= low:
        return 0.0
    if value >= high:
        return 1.0
    if value <= mid:
        return 0.5 * (value - low) / max(1e-9, mid - low)
    return 0.5 + 0.5 * (value - mid) / max(1e-9, high - mid)


def levels_to_ambient_patch(levels: Mapping[str, float]) -> dict[str, Any]:
    """把 0–1 抽象档位映射成受限的 ``ambient`` 参数组。"""
    patch: dict[str, Any] = {}
    if "proactive_level" in levels:
        p = _clamp(float(levels["proactive_level"]))
        join_conf = round(_piecewise_lerp(p, 0.55, 0.25, 0.10), 2)
        addr_raw = round(_piecewise_lerp(p, 0.45, 0.20, 0.08), 2)
        addr_conf = max(0.01, min(round(join_conf - 0.02, 2), addr_raw))
        patch.update(
            {
                "cooldown_s": round(_piecewise_lerp(p, 1800.0, 600.0, 180.0), 1),
                "quota_per_hour": int(round(_piecewise_lerp(p, 1.0, 4.0, 8.0))),
                "quota_per_day": int(round(_piecewise_lerp(p, 6.0, 30.0, 60.0))),
                "join_confidence": join_conf,
                "addressed_confidence": addr_conf,
                "max_speak_ratio": round(_piecewise_lerp(p, 0.01, 0.03, 0.08), 3),
            }
        )
    if "question_sensitivity" in levels:
        q = _clamp(float(levels["question_sensitivity"]))
        patch["question_bonus_scale"] = round(_piecewise_lerp(q, 0.0, 1.0, 1.5), 2)
    if "followup_level" in levels:
        f = _clamp(float(levels["followup_level"]))
        patch.update(
            {
                "max_reply_chain": int(round(_piecewise_lerp(f, 1.0, 2.0, 4.0))),
                "reply_min_gap_s": round(_piecewise_lerp(f, 600.0, 180.0, 60.0), 1),
                "reply_window_s": round(_piecewise_lerp(f, 60.0, 120.0, 240.0), 1),
            }
        )
    return patch


def ambient_to_levels(
    cfg: AmbientConfig, saved_profile: Mapping[str, Any] | None = None
) -> dict[str, float]:
    """根据当前生效配置与已保存档位还原 0–1 抽象维度读数。"""
    proactive_est = (
        _inv_piecewise(float(cfg.cooldown_s), 1800.0, 600.0, 180.0)
        + _inv_piecewise(float(cfg.quota_per_hour or 4), 1.0, 4.0, 8.0)
        + _inv_piecewise(float(cfg.join_confidence), 0.55, 0.25, 0.10)
    ) / 3.0
    question_est = _inv_piecewise(float(cfg.question_bonus_scale), 0.0, 1.0, 1.5)
    followup_est = (
        _inv_piecewise(float(cfg.max_reply_chain), 1.0, 2.0, 4.0)
        + _inv_piecewise(float(cfg.reply_min_gap_s), 600.0, 180.0, 60.0)
        + _inv_piecewise(float(cfg.reply_window_s), 60.0, 120.0, 240.0)
    ) / 3.0

    estimated = {
        "proactive_level": round(_clamp(proactive_est), 2),
        "question_sensitivity": round(_clamp(question_est), 2),
        "followup_level": round(_clamp(followup_est), 2),
    }
    saved = saved_profile or {}
    for key in PROFILE_DIMENSIONS:
        raw = saved.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
            estimated[key] = round(_clamp(float(raw)), 2)
    return estimated


class GroupTuningToolSession:
    """暴露给当前群会话的发言倾向 Get/Set 内置工具会话。"""

    server = GROUP_TUNE_TOOL_SERVER

    def __init__(
        self,
        store: GroupConfigStore,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._clock = clock
        self._feedback: dict[tuple[str, str], dict[str, float]] = {}

    async def list_tools(self) -> list[MCPToolInfo]:
        ctx = tool_context_now()
        if ctx.channel != "group" or not ctx.channel_id:
            return []
        cfg = self._store.ambient_for(ctx.channel_id)
        if not cfg.self_tune_enabled:
            return []
        return [
            MCPToolInfo(self.server, GET_PROFILE_TOOL, _GET_DESCRIPTION, _GET_SCHEMA),
            MCPToolInfo(self.server, SET_PROFILE_TOOL, _SET_DESCRIPTION, _SET_SCHEMA),
        ]

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> ToolResult:
        ctx = tool_context_now()
        if ctx.channel != "group" or not ctx.channel_id:
            return ToolResult(_DENIED, is_error=True)
        group_id = ctx.channel_id
        cfg = self._store.ambient_for(group_id)
        if not cfg.self_tune_enabled:
            return ToolResult(_DENIED, is_error=True)

        args = dict(arguments or {})
        if name == GET_PROFILE_TOOL:
            if args:
                return ToolResult(_BAD_ARGS, is_error=True)
            return self._handle_get(group_id, cfg)
        if name == SET_PROFILE_TOOL:
            return self._handle_set(group_id, cfg, ctx.user_id, ctx.is_admin, args)
        return ToolResult(f"未知工具：{name}", is_error=True)

    def _handle_get(self, group_id: str, cfg: AmbientConfig) -> ToolResult:
        state = self._store.self_tune_state(group_id)
        levels = ambient_to_levels(cfg, state.get("profile") if isinstance(state, dict) else None)
        now = self._clock()
        last_at = float(state.get("last_adjusted_at") or 0.0) if isinstance(state, dict) else 0.0
        cooldown_left = max(0, int(round(float(cfg.self_tune_cooldown_s) - (now - last_at)))) if last_at > 0 else 0
        history = list(state.get("history") or []) if isinstance(state, dict) else []
        payload = {
            "levels": levels,
            "customized": bool(state.get("profile")) if isinstance(state, dict) else False,
            "cooldown_remaining_s": cooldown_left,
            "min_reporters": int(cfg.self_tune_min_reporters),
            "max_step": float(cfg.self_tune_max_step),
            "pending_feedback": self._pending_summary(group_id, now),
            "last_reason": history[-1].get("reason", "") if history else "",
        }
        return ToolResult(json.dumps(payload, ensure_ascii=False))

    def _handle_set(
        self,
        group_id: str,
        cfg: AmbientConfig,
        user_id: str,
        is_admin: bool,
        args: dict[str, Any],
    ) -> ToolResult:
        allowed_keys = {*PROFILE_DIMENSIONS, "reset", "reason"}
        if set(args) - allowed_keys:
            return ToolResult(_BAD_ARGS, is_error=True)

        reason = str(args.get("reason") or "").strip()[:80]
        if not reason:
            return ToolResult("请提供调整原因（reason）。", is_error=True)

        do_reset = bool(args.get("reset", False))
        if "reset" in args and not isinstance(args.get("reset"), bool):
            return ToolResult(_BAD_ARGS, is_error=True)

        requested: dict[str, float] = {}
        for dim in PROFILE_DIMENSIONS:
            if dim not in args or args[dim] is None:
                continue
            raw_val = args[dim]
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                return ToolResult(_BAD_ARGS, is_error=True)
            val = float(raw_val)
            if not math.isfinite(val) or not 0.0 <= val <= 1.0:
                return ToolResult(f"{dim} 必须在 0.0 到 1.0 之间。", is_error=True)
            requested[dim] = val

        if not do_reset and not requested:
            return ToolResult(_BAD_ARGS, is_error=True)

        now = self._clock()
        state = self._store.self_tune_state(group_id)
        last_at = float(state.get("last_adjusted_at") or 0.0) if isinstance(state, dict) else 0.0
        cooldown_s = float(cfg.self_tune_cooldown_s)
        if last_at > 0 and (now - last_at) < cooldown_s and not (is_admin and do_reset):
            left = max(1, int(round(cooldown_s - (now - last_at))))
            return ToolResult(f"本群发言倾向刚调整过，请在 {left} 秒后再试。", is_error=True)

        if do_reset:
            if not is_admin and int(cfg.self_tune_min_reporters) > 1:
                ok, count, needed = self._record_vote(group_id, "reset", user_id, now, int(cfg.self_tune_min_reporters))
                if not ok:
                    return ToolResult(
                        f"已记录恢复默认倾向的反馈（{count}/{needed} 位群友），需要更多群友一致确认或由群管理员操作。"
                    )
            cleared = self._store.clear_self_tune(group_id)
            self._clear_votes(group_id)
            actor = "admin" if is_admin else "consensus"
            _log.info(f"group self-tune reset group={group_id[:8]}… cleared={cleared} actor={actor}")
            return ToolResult("已撤销自动调节并恢复本群原有发言倾向。")

        current_levels = ambient_to_levels(cfg, state.get("profile") if isinstance(state, dict) else None)
        max_step = float(cfg.self_tune_max_step)
        target_levels = dict(current_levels)
        directions: list[str] = []
        changed = False
        for dim, wanted in requested.items():
            cur = current_levels[dim]
            clamped = round(_clamp(wanted, max(0.0, cur - max_step), min(1.0, cur + max_step)), 2)
            target_levels[dim] = clamped
            if clamped > cur:
                directions.append(f"{dim}:up")
                changed = True
            elif clamped < cur:
                directions.append(f"{dim}:down")
                changed = True

        if not changed:
            return ToolResult("当前发言倾向已处于目标档位，无需重复调整。")

        sig = ",".join(sorted(directions))
        if not is_admin and int(cfg.self_tune_min_reporters) > 1:
            ok, count, needed = self._record_vote(group_id, sig, user_id, now, int(cfg.self_tune_min_reporters))
            if not ok:
                return ToolResult(
                    f"已记录群友反馈（当前 {count}/{needed} 位），需要更多群友一致反馈或由群管理员确认后再调整。"
                )

        patch = levels_to_ambient_patch(target_levels)
        existing_managed = set(state.get("managed_fields") or []) if isinstance(state, dict) else set()
        managed = sorted(existing_managed | {f"ambient.{key}" for key in patch})
        history = list(state.get("history") or []) if isinstance(state, dict) else []
        history.append(
            {
                "ts": round(now, 3),
                "reason": reason,
                "actor": "admin" if is_admin else "consensus",
                "before": current_levels,
                "after": target_levels,
            }
        )
        new_state = {
            "profile": target_levels,
            "managed_fields": managed,
            "last_adjusted_at": round(now, 3),
            "history": history[-_HISTORY_LIMIT:],
        }

        try:
            version = self._store.version_of(group_id)
            self._store.patch_group(
                group_id,
                set_sections={"ambient": patch},
                self_tune=new_state,
                expected_version=version,
            )
        except (GroupConfigConflictError, GroupConfigError) as exc:
            return ToolResult(f"调整未成功保存：{exc}", is_error=True)

        self._clear_votes(group_id)
        _log.info(
            f"group self-tune applied group={group_id[:8]}… actor={'admin' if is_admin else 'consensus'} "
            f"levels={target_levels} reason={reason}"
        )
        return ToolResult(
            json.dumps(
                {
                    "status": "updated",
                    "before": current_levels,
                    "after": target_levels,
                    "reason": reason,
                },
                ensure_ascii=False,
            )
        )

    def _record_vote(
        self, group_id: str, sig: str, user_id: str, now: float, needed: int
    ) -> tuple[bool, int, int]:
        key = (group_id, sig)
        voters = self._feedback.setdefault(key, {})
        cutoff = now - _FEEDBACK_WINDOW_S
        for uid, stamp in list(voters.items()):
            if stamp <= cutoff:
                voters.pop(uid, None)
        voters[user_id or "unknown"] = now
        count = len(voters)
        return count >= needed, count, needed

    def _clear_votes(self, group_id: str) -> None:
        for key in [item for item in self._feedback if item[0] == group_id]:
            self._feedback.pop(key, None)

    def _pending_summary(self, group_id: str, now: float) -> dict[str, int]:
        cutoff = now - _FEEDBACK_WINDOW_S
        summary: dict[str, int] = {}
        for (gid, sig), voters in list(self._feedback.items()):
            if gid != group_id:
                continue
            active = {uid: ts for uid, ts in voters.items() if ts > cutoff}
            if active:
                self._feedback[(gid, sig)] = active
                summary[sig] = len(active)
            else:
                self._feedback.pop((gid, sig), None)
        return summary


__all__ = [
    "GET_PROFILE_TOOL",
    "PROFILE_DIMENSIONS",
    "SET_PROFILE_TOOL",
    "GroupTuningToolSession",
    "ambient_to_levels",
    "levels_to_ambient_patch",
]
