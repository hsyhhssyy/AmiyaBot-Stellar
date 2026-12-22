"""控制台群聊管理（聊天记录、按群配置、观察状态、自调节与用户屏蔽）State Mixin。"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from pydantic import ValidationError

from stellar.config import (
    BLOCK_LEVELS,
    BlocklistError,
    GroupConfigConflictError,
    GroupConfigError,
    fold_profiles,
)
from stellar.config.models import (
    AmbientConfig,
    BehaviorConfig,
    overridable_fields,
    overridable_sections,
    section_model,
)
from stellar.core.accounts import AccountGroupMap
from stellar.core.logging import get_logger
from stellar.integrations.group_tune import ambient_to_levels
from stellar.webui.schema import describe_group_fields, describe_group_sections

_log = get_logger(stage="webui")
GROUP_PROBE_LIMIT = 24
# 聊天记录一页多少条：够铺满一屏多一点，再多就是一次请求里塞几百个气泡
CHAT_PAGE_DEFAULT = 80
CHAT_PAGE_LIMIT = 200


def _int_query(params: dict[str, list[str]], key: str, default: int, low: int, high: int) -> int:
    """取一个夹在 ``[low, high]`` 的整数查询参数；非法值退回默认值。"""
    raw = (params.get(key) or [""])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _ambient_from_raw(raw: dict[str, Any]) -> AmbientConfig:
    """从文件里的 ``ambient`` 段取一份接话参数；坏值退回整套默认。"""
    block = raw.get("ambient")
    try:
        return AmbientConfig.model_validate(block if isinstance(block, dict) else {})
    except ValidationError:
        return AmbientConfig()


def _behavior_from_raw(raw: dict[str, Any]) -> BehaviorConfig:
    """从配置原文解析一份完整行为参数；单段损坏时该段退回默认。"""
    sections: dict[str, Any] = {}
    for name in overridable_sections():
        model = section_model(name)
        if model is None:
            continue
        block = raw.get(name)
        try:
            sections[name] = model.model_validate(block if isinstance(block, dict) else {})
        except ValidationError:
            sections[name] = model()
    return BehaviorConfig(**sections)


def _overridable_dump(behavior: BehaviorConfig) -> dict[str, dict[str, Any]]:
    """按可覆盖字段裁剪每段配置字典，自动排除 ``global_only`` 与敏感凭据。"""
    tts_provider = behavior.tts.provider
    dumped: dict[str, dict[str, Any]] = {}
    for sec in overridable_sections():
        fields = overridable_fields(sec, tts_provider=tts_provider)
        if not fields:
            continue
        sec_dump = getattr(behavior, sec).model_dump()
        dumped[sec] = {key: sec_dump[key] for key in fields if key in sec_dump}
    return dumped


class _GroupsStateMixin:
    """群聊列表、详情、分群全段覆盖、自调节撤销与屏蔽名单方法集。"""

    def _accounts_view(self) -> list[dict[str, Any]]:
        """当前配置了哪些机器人账号（群聊管理切换与回复记录账号列共用）。"""
        settings = self.settings
        if settings is None:
            return []
        return [
            {"id": account.id, "name": account.name or account.id, "appid": account.qq_appid}
            for account in settings.secrets.accounts
        ]

    def _default_account_id(self) -> str:
        accounts = self._accounts_view()
        return accounts[0]["id"] if accounts else ""

    def _group_account(self, group_id: str) -> str:
        """这个群属于哪个账号：优先持久映射，其次聊天记录，最后回落到默认账号。"""
        group = str(group_id or "").strip()
        if not group:
            return self._default_account_id()
        store: AccountGroupMap | None = getattr(self, "group_accounts", None)
        if store is not None:
            owner = store.account_of(group)
            if owner:
                return owner
        local: dict[str, str] = getattr(self, "_group_account_local", None) or {}
        if local.get(group):
            return local[group]
        chatlog = getattr(self, "chatlog", None)
        if chatlog is not None:
            owner = chatlog.account_of(group)
            if owner:
                return owner
        return self._default_account_id()

    def _bind_group_account(self, group_id: str, account: str) -> None:
        owner = str(account or "").strip()
        group = str(group_id or "").strip()
        if not owner or not group:
            return
        if not isinstance(getattr(self, "_group_account_local", None), dict):
            self._group_account_local = {}
        self._group_account_local[group] = owner
        store: AccountGroupMap | None = getattr(self, "group_accounts", None)
        if store is not None:
            try:
                store.bind(owner, group)
            except Exception as exc:  # 展示归属失败不能挡住保存
                _log.debug(f"group account bind failed err={type(exc).__name__}: {exc}")

    def _directory_call(self, name: str, account: str, *args: Any) -> Any:
        """调群目录方法；支持带 account 的路由目录，也兼容只收位置参数的测试替身。"""
        directory = self.group_directory
        if directory is None:
            return None
        fn = getattr(directory, name)
        if account:
            try:
                return fn(*args, account=account)
            except TypeError:
                pass
        return fn(*args)

    def group_names(self, group_ids: list[str], account: str = "") -> dict[str, Any]:
        """批量把群标识解析成群名；失败也返回 ``ok``，由前端用短标识兜底。"""
        directory = self.group_directory
        if directory is None:
            return {"ok": True, "names": {}, "error": "群名称解析不可用（控制台未连上机器人）"}
        try:
            names, error = self._directory_call("resolve", account, group_ids)
        except Exception as exc:  # 展示层失败不该让请求 500
            return {"ok": True, "names": {}, "error": f"群名称解析失败（{type(exc).__name__}）", "reasons": {}}
        # 每个群为什么没有名字：11253 是没白名单、11255 是群已注销、超时是网络。
        # 页面上用同一条「短标识」兜底，原因只能在这里带出来，否则只能翻日志。
        reasons: dict[str, str] = {}
        reason_of = getattr(directory, "reasons", None)
        if callable(reason_of):
            try:
                raw_reasons = self._directory_call("reasons", account, group_ids)
                reasons = {str(key): str(value) for key, value in (raw_reasons or {}).items()}
            except Exception as exc:  # 拿不到原因不影响名字本身
                _log.debug(f"group name reasons failed err={type(exc).__name__}: {exc}")
        return {"ok": True, "names": names, "error": error, "reasons": reasons}

    def _archive_snapshot(self, name: str) -> dict[str, Any]:
        """读某个学习档案组件的快照；没装配或读失败一律当空。"""
        source = self.sources.get(name)
        if source is None:
            return {}
        try:
            data = source.snapshot()
        except Exception as exc:  # 读不到只少一块信息，不该让整页失败
            _log.debug(f"{name} snapshot failed err={type(exc).__name__}: {exc}")
            return {}
        return data if isinstance(data, dict) else {}

    def _group_profile(self) -> dict[str, Any]:
        """群聊页共用的「模型配置」视图：组合表与当前绑定。"""
        raw, _err = self._read_parsed()
        block = raw.get("profiles")
        folded = fold_profiles(block if isinstance(block, dict) else {})
        presets = [
            {"id": str(entry.get("id") or ""), "name": str(entry.get("name") or entry.get("id") or "")}
            for entry in folded["role_presets"]
            if isinstance(entry, dict) and str(entry.get("id") or "").strip()
        ]
        bindings = {
            str(entry.get("group") or "").strip(): str(entry.get("preset") or "").strip()
            for entry in folded["bindings"]
            if isinstance(entry, dict) and str(entry.get("group") or "").strip()
        }
        return {"presets": presets, "bindings": bindings, "active": str(folded.get("active") or "")}

    def groups_view(self, account: str = "") -> dict[str, Any]:
        """群聊管理页：群列表 + 模型组合 + 接话字段表（可按账号切换展示的群）。"""
        accounts = self._accounts_view()
        selected_account = str(account or "").strip() or (accounts[0]["id"] if accounts else "")
        profile = self._group_profile()
        style = self._archive_snapshot("style")
        groupkb = self._archive_snapshot("kb")
        style_groups = {
            str(item.get("group_id") or ""): item
            for item in (style.get("groups") or [])
            if isinstance(item, dict) and str(item.get("group_id") or "").strip()
        }
        kb_groups = {
            str(item.get("group_id") or ""): item
            for item in (groupkb.get("groups") or [])
            if isinstance(item, dict) and str(item.get("group_id") or "").strip()
        }

        store = self.group_config
        block_store = self.blocklist
        section_overrides = (
            {group: store.override_sections(group) for group in store.groups()} if store is not None else {}
        )
        ids = set(profile["bindings"]) | set(style_groups) | set(kb_groups) | set(section_overrides)
        if block_store is not None:
            # 只被屏蔽过、还没学到东西的群也要列出来，否则名单没有入口管理
            ids |= set(block_store.groups())
        if self.chatlog is not None:
            # 只在聊天记录里出现过的群也要列出来，否则那个聊天窗口没有入口
            ids |= set(self.chatlog.groups())

        preset_names = {item["id"]: item["name"] for item in profile["presets"]}
        groups: list[dict[str, Any]] = []
        for group_id in ids:
            owner = self._group_account(group_id)
            if selected_account and accounts and owner != selected_account:
                continue
            style_item = style_groups.get(group_id) or {}
            kb_item = kb_groups.get(group_id) or {}
            preset = profile["bindings"].get(group_id, "")
            override_count = sum(
                len(fields) for fields in (section_overrides.get(group_id) or {}).values() if isinstance(fields, dict)
            )
            groups.append(
                {
                    "id": group_id,
                    "messages": max(
                        int(style_item.get("messages_seen") or 0), int(kb_item.get("messages_seen") or 0)
                    ),
                    "level": int(style_item.get("level") or 0),
                    "level_text": str(style_item.get("level_text") or ""),
                    "notes": int(kb_item.get("note_count") or 0),
                    "preset": preset,
                    "preset_name": preset_names.get(preset, preset) or "默认模型",
                    "override_count": override_count,
                    "blocked_count": len(block_store.users(group_id)) if block_store is not None else 0,
                    "observing": self._group_observe_status(group_id),
                    "account": owner,
                }
            )
        groups.sort(key=lambda item: (-item["messages"], item["id"]))
        # 在群状态不在这里探测：15 个群就要问 15 次 bot_state，列表会被网络拖住。
        # 前端加载后再单独请求 /api/groups/membership，标记到了就染红。
        for item in groups:
            item["in_group"] = None

        raw, _err = self._read_parsed()
        ambient = _ambient_from_raw(raw)
        behavior = _behavior_from_raw(raw)
        return {
            "ok": True,
            "groups": groups,
            "accounts": accounts,
            "account": selected_account,
            "presets": profile["presets"],
            "active": profile["active"],
            "bindings": [{"group": group, "preset": preset} for group, preset in profile["bindings"].items()],
            "ambient": {
                "global": ambient.model_dump(),
                "fields": describe_group_fields(),
                # 救援模式下没有 store：字段能看，但覆盖写不进去
                "editable": store is not None,
                "dir": str(store.root) if store is not None else "",
            },
            "sections": describe_group_sections(tts_provider=behavior.tts.provider),
            "style": {
                "available": bool(style),
                "stats": style.get("stats") or {},
                "config": style.get("config") or {},
            },
            "kb": {
                "available": bool(groupkb),
                "stats": groupkb.get("stats") or {},
                "config": groupkb.get("config") or {},
            },
        }

    def _group_observe_status(self, group_id: str) -> dict[str, Any]:
        """读取群观察期状态；未装配或出错时返回空映射。"""
        fn = self.observe_status
        if fn is None:
            return {}
        try:
            data = fn(group_id)
        except Exception as exc:
            _log.debug(f"observe status failed group={group_id[:8]}… err={type(exc).__name__}: {exc}")
            return {}
        return data if isinstance(data, dict) else {}

    def group_membership(self, group_ids: list[str], account: str = "") -> dict[str, Any]:
        """批量判断机器人在不在群：只返回判得出来的项，``None`` 的群不进结果。"""
        directory = self.group_directory
        if directory is None:
            return {"ok": True, "states": {}, "error": "在群状态解析不可用（控制台未连上机器人）"}
        try:
            states, error = self._directory_call("membership", account, group_ids[:GROUP_PROBE_LIMIT])
        except Exception as exc:  # 展示层失败不该让请求 500
            return {"ok": True, "states": {}, "error": f"在群状态解析失败（{type(exc).__name__}）"}
        return {"ok": True, "states": states, "error": error}

    def group_chat(self, params: dict[str, list[str]]) -> dict[str, Any]:
        """某个群的聊天记录（旧→新）。

        两种取法：``before=<seq>`` 向前翻页（``has_more`` 说明还有更早的），
        ``after=<seq>`` 只取增量（窗口自动刷新用）。
        """
        group = (params.get("group") or [""])[0].strip()
        account = (params.get("account") or [""])[0].strip()
        if not group:
            return {"ok": False, "message": "缺少群标识", "messages": [], "total": 0}
        log = self.chatlog
        if log is None:
            return {"ok": True, "enabled": False, "messages": [], "total": 0, "has_more": False}
        messages, has_more = log.history(
            group,
            limit=_int_query(params, "limit", CHAT_PAGE_DEFAULT, 1, CHAT_PAGE_LIMIT),
            before=_int_query(params, "before", 0, 0, 2**31),
            after=_int_query(params, "after", 0, 0, 2**31),
            account=account,
        )
        return {
            "ok": True,
            "enabled": log.enabled,
            "group": group,
            "account": account or self._group_account(group),
            "messages": messages,
            "total": log.count(group),
            "has_more": has_more,
        }

    def group_members(self, params: dict[str, list[str]]) -> dict[str, Any]:
        """把 @ 的 member_openid 还原成群昵称（聊天窗口用；失败就显示短标识）。"""
        group = (params.get("group") or [""])[0].strip()
        account = (params.get("account") or [""])[0].strip()
        raw = (params.get("users") or [""])[0]
        ids = [part.strip() for part in raw.split(",") if part.strip()][:20]
        if not group or not ids:
            return {"ok": True, "names": {}, "error": ""}
        directory = self.group_directory
        if directory is None:
            return {"ok": True, "names": {}, "error": "成员昵称解析不可用（控制台未连上机器人）"}
        resolve = getattr(directory, "members", None)
        if not callable(resolve):
            return {"ok": True, "names": {}, "error": "成员昵称解析不可用（适配器版本偏低）"}
        try:
            names, error = self._directory_call("members", account, group, ids)
        except Exception as exc:  # 展示层失败不该让请求 500
            return {"ok": True, "names": {}, "error": f"成员昵称解析失败（{type(exc).__name__}）"}
        return {"ok": True, "names": names, "error": error}

    def clear_group_chat(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """清空某个群的聊天记录（只清内存视图；归档随轮转淘汰）。"""
        group = str(payload.get("group") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}
        self._bind_group_account(group, str(payload.get("account") or ""))
        log = self.chatlog
        if log is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "message": "聊天记录未就绪（救援模式）"}
        removed = log.clear(group)
        _log.info(f"group chat cleared group={group[:8]}… count={removed}")
        return HTTPStatus.OK, {"ok": True, "group": group, "removed": removed}

    def group_detail(self, group_id: str, account: str = "") -> tuple[int, dict[str, Any]]:
        """单个群：实时档案 + 模型绑定 + 接话覆盖 + 风格/记忆明细。"""
        target = str(group_id or "").strip()
        if not target:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}
        account_hint = str(account or "").strip() or self._group_account(target)

        profile = self._group_profile()
        preset = profile["bindings"].get(target, "")
        preset_names = {item["id"]: item["name"] for item in profile["presets"]}

        info: dict[str, Any] = {}
        info_error = "群信息解析不可用（控制台未连上机器人）"
        if self.group_directory is not None:
            try:
                info, info_error = self._directory_call("detail", account_hint, target)
            except Exception as exc:  # 展示层失败不该让请求 500
                info, info_error = {}, f"群信息解析失败（{type(exc).__name__}）"

        store = self.group_config
        overrides = store.override(target) if store is not None else {}
        section_overrides = store.override_sections(target) if store is not None else {}
        version = store.version_of(target) if store is not None else 0
        raw, _err = self._read_parsed()
        ambient = _ambient_from_raw(raw)
        behavior = _behavior_from_raw(raw)
        effective_behavior = store.resolve(target) if store is not None else behavior
        effective = store.ambient_for(target).model_dump() if store is not None else ambient.model_dump()
        self_tune_raw = store.self_tune_state(target) if store is not None else {}
        self_tune_levels = ambient_to_levels(
            effective_behavior.ambient,
            self_tune_raw.get("profile") if isinstance(self_tune_raw, dict) else None,
        )
        self_tune = {
            **self_tune_raw,
            "levels": self_tune_levels,
            "managed_fields": list(self_tune_raw.get("managed_fields") or []),
            "history": list(self_tune_raw.get("history") or []),
            "enabled": effective_behavior.ambient.self_tune_enabled,
        }
        # None = 判不出来（无权限 / 超时），页面只对 False 做「已退群」处理
        in_group = info.get("in_group") if isinstance(info, dict) else None
        blocked_users: list[dict[str, Any]] = []
        if self.blocklist is not None:
            blocked_users = [
                {"user_id": item.user_id, "level": item.level, "added_at": item.added_at}
                for item in self.blocklist.users(target)
            ]

        style = self._archive_snapshot("style")
        style_item = next(
            (
                item
                for item in (style.get("groups") or [])
                if isinstance(item, dict) and str(item.get("group_id") or "") == target
            ),
            {},
        )

        notes: list[dict[str, Any]] = []
        kb = self._archive_snapshot("kb")
        source = self.sources.get("kb")
        if source is not None and source.detail is not None:
            try:
                notes = source.detail(target) or []
            except Exception as exc:  # 读不到记忆只影响这一块
                _log.debug(f"kb notes failed group={target[:8]}… err={type(exc).__name__}: {exc}")
        kb_item = next(
            (
                item
                for item in (kb.get("groups") or [])
                if isinstance(item, dict) and str(item.get("group_id") or "") == target
            ),
            {},
        )

        return HTTPStatus.OK, {
            "ok": True,
            "group": target,
            "account": account_hint,
            "info": info,
            "info_error": info_error,
            "in_group": in_group,
            "preset": preset,
            "preset_name": preset_names.get(preset, preset) or "默认模型",
            "presets": profile["presets"],
            "active": profile["active"],
            "version": version,
            "overrides": overrides,
            "section_overrides": section_overrides,
            "global_sections": _overridable_dump(behavior),
            "effective_sections": _overridable_dump(effective_behavior),
            "group_sections": describe_group_sections(tts_provider=behavior.tts.provider),
            "observing": self._group_observe_status(target),
            "self_tune": self_tune,
            "ambient": {
                "global": ambient.model_dump(),
                "effective": effective,
                "fields": describe_group_fields(),
                "editable": store is not None,
            },
            "style": style_item,
            "kb": {"notes": notes, "group": kb_item},
            "blocked": {"users": blocked_users, "levels": list(BLOCK_LEVELS)},
        }

    def save_group_ambient(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """整份替换某群的接话覆盖；``values`` 为空表等于恢复全部继承。"""
        store = self.group_config
        if store is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "message": "分群配置未就绪（救援模式或没装配接话组件）",
            }
        group = str(payload.get("group") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}
        values = payload.get("values")
        if values is None:
            values = {}
        if not isinstance(values, dict):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "values 应当是字段表"}
        version = payload.get("version")
        if version is not None and (not isinstance(version, int) or isinstance(version, bool)):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "version 应当是整数"}

        try:
            saved = store.save_ambient(group, values, expected_version=version)
        except GroupConfigConflictError as exc:
            return HTTPStatus.CONFLICT, {
                "ok": False,
                "code": "conflict",
                "expected_version": exc.expected,
                "actual_version": exc.actual,
                "message": str(exc),
            }
        except GroupConfigError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": str(exc)}
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"写盘失败：{exc}"}
        account = str(payload.get("account") or "").strip()
        self._bind_group_account(group, account)
        _log.info(f"group ambient saved group={group[:8]}… fields={len(saved)}")
        return HTTPStatus.OK, {
            "ok": True,
            "group": group,
            "account": account or self._group_account(group),
            "version": store.version_of(group),
            "overrides": saved,
            "view": self.groups_view(account),
        }

    def save_group_config(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """按段写入/删除某群配置覆盖，支持乐观锁版本冲突检测。"""
        store = self.group_config
        if store is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "message": "分群配置未就绪（救援模式或没装配分群配置存储）",
            }
        group = str(payload.get("group") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}

        set_sections = payload.get("set")
        if set_sections is None:
            set_sections = {}
        if not isinstance(set_sections, dict):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "set 应当是分段字段表"}

        delete_fields = payload.get("delete")
        if delete_fields is None:
            delete_fields = {}
        if not isinstance(delete_fields, dict):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "delete 应当是分段字段列表"}

        version = payload.get("version")
        if version is not None and (not isinstance(version, int) or isinstance(version, bool)):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "version 应当是整数"}

        try:
            override = store.patch_group(
                group,
                set_sections=set_sections,
                delete_fields=delete_fields,
                expected_version=version,
            )
        except GroupConfigConflictError as exc:
            return HTTPStatus.CONFLICT, {
                "ok": False,
                "code": "conflict",
                "expected_version": exc.expected,
                "actual_version": exc.actual,
                "message": str(exc),
            }
        except GroupConfigError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": str(exc)}
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"写盘失败：{exc}"}
        total = sum(len(fields) for fields in override.sections.values())
        account = str(payload.get("account") or "").strip()
        self._bind_group_account(group, account)
        _log.info(f"group config saved group={group[:8]}… fields={total} version={override.version}")
        return HTTPStatus.OK, {
            "ok": True,
            "group": group,
            "account": account or self._group_account(group),
            "version": override.version,
            "section_overrides": override.sections,
            "overrides": override.ambient,
            "view": self.groups_view(account),
        }

    def reset_group_self_tune(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """撤销本群由工具写入的自动调参项，保留管理员手工配置。"""
        store = self.group_config
        if store is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "message": "分群配置未就绪（救援模式或没装配分群配置存储）",
            }
        group = str(payload.get("group") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}
        try:
            cleared = store.clear_self_tune(group)
        except GroupConfigError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": str(exc)}
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"写盘失败：{exc}"}
        _log.info(f"group self_tune reset group={group[:8]}… cleared={cleared}")
        account = str(payload.get("account") or "").strip()
        return HTTPStatus.OK, {
            "ok": True,
            "group": group,
            "account": account or self._group_account(group),
            "cleared": cleared,
            "version": store.version_of(group),
            "section_overrides": store.override_sections(group),
            "overrides": store.override(group),
            "view": self.groups_view(account),
        }

    def delete_group(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """从群聊管理里删掉一个群：解绑模型组合、清分群覆盖、清风格与记忆。

        顺序是「先动配置，再动档案」：解绑失败就整体中止，避免出现
        「绑定还在、档案没了」的半删状态。档案删除失败只记录，列表里会继续显示该群。
        """
        group = str(payload.get("group") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}

        profile = self._group_profile()
        unbound = False
        if group in profile["bindings"]:
            next_bindings = [
                {"group": item, "preset": preset}
                for item, preset in profile["bindings"].items()
                if item != group
            ]
            status, body = self.save_profiles({"bindings": next_bindings})
            if status != HTTPStatus.OK or not body.get("ok"):
                return status, {
                    "ok": False,
                    "message": body.get("message") or "解除模型绑定失败，未删除",
                    "issues": body.get("issues") or [],
                }
            unbound = True

        store = self.group_config
        cleared = False
        if store is not None:
            try:
                cleared = store.clear(group)
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"删分群覆盖失败：{exc}"}
        blocked_cleared = False
        if self.blocklist is not None:
            try:
                blocked_cleared = self.blocklist.clear(group)
            except BlocklistError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": str(exc)}

        removed: dict[str, bool] = {}
        for name in ("style", "kb"):
            source = self.sources.get(name)
            if source is None or source.reset is None:
                continue
            try:
                removed[name] = bool(source.reset(group))
            except Exception as exc:  # 档案删除失败不该让请求 500，列表里会继续显示
                _log.warning(f"group archive reset failed name={name} group={group[:8]}… err={exc}")
                removed[name] = False

        chat_cleared = 0
        if self.chatlog is not None:
            chat_cleared = self.chatlog.clear(group)

        account = str(payload.get("account") or "").strip()
        store_map: AccountGroupMap | None = getattr(self, "group_accounts", None)
        if store_map is not None:
            try:
                store_map.forget(group)
            except Exception as exc:
                _log.debug(f"group account forget failed err={type(exc).__name__}: {exc}")
        _log.info(
            f"group deleted group={group[:8]}… unbound={unbound} overrides={cleared} "
            f"archives={removed} chat={chat_cleared}"
        )
        return HTTPStatus.OK, {
            "ok": True,
            "group": group,
            "account": account,
            "unbound": unbound,
            "cleared_overrides": cleared,
            "cleared_blocked": blocked_cleared,
            "archives": removed,
            "cleared_chat": chat_cleared,
            "view": self.groups_view(account),
        }

    def save_blocked(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """增删改一个群的屏蔽名单；只有 ignore / drop 两档。"""
        store = self.blocklist
        if store is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "message": "屏蔽名单未就绪（救援模式）"}
        group = str(payload.get("group") or "").strip()
        user_id = str(payload.get("user_id") or "").strip()
        if not group:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少群标识"}
        if not user_id:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少用户标识"}

        action = str(payload.get("action") or "set").strip().lower()
        try:
            if action == "remove":
                removed = store.remove(group, user_id)
                _log.info(f"blocked user removed group={group[:8]}… removed={removed}")
            else:
                entry = store.set_level(group, user_id, str(payload.get("level") or ""))
                removed = False
                _log.info(f"blocked user saved group={group[:8]}… level={entry.level}")
        except BlocklistError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": str(exc)}

        users = [
            {"user_id": item.user_id, "level": item.level, "added_at": item.added_at}
            for item in store.users(group)
        ]
        self._bind_group_account(group, str(payload.get("account") or ""))
        return HTTPStatus.OK, {
            "ok": True,
            "group": group,
            "removed": removed,
            "users": users,
            "blocked_count": len(users),
        }

    def _style_groups(self) -> list[dict[str, Any]]:
        """群风格已记录的群（按活跃度排序）；没装配风格组件时为空。"""
        source = self.sources.get("style")
        if source is None:
            return []
        try:
            data = source.snapshot()
        except Exception as exc:  # 读不到候选不该让整页失败
            _log.debug(f"style groups failed err={type(exc).__name__}: {exc}")
            return []
        groups = data.get("groups") if isinstance(data, dict) else None
        result: list[dict[str, Any]] = []
        for item in groups or []:
            if not isinstance(item, dict):
                continue
            group_id = str(item.get("group_id") or "").strip()
            if not group_id:
                continue
            result.append(
                {
                    "id": group_id,
                    "messages": int(item.get("messages_seen") or 0),
                    "level": int(item.get("level") or 0),
                    "level_text": str(item.get("level_text") or ""),
                }
            )
        return result
