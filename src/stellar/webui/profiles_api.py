"""控制台模型配置（预设、角色组合、默认模型与连通测试）State Mixin。"""

from __future__ import annotations

import re
import sys
from http import HTTPStatus
from typing import Any

import yaml
from pydantic import ValidationError

from stellar.config import (
    LLM_ROLES,
    ROLE_LABELS,
    LLMConfig,
    ProfilesSection,
    check_profiles,
    fold_profiles,
    normalize_legacy_provider,
)
from stellar.core.logging import get_logger
from stellar.webui.probe import chat_probe
from stellar.webui.schema import describe_profile_fields
from stellar.webui.yamlpatch import ConfigDocument, render_section, write_config

_log = get_logger(stage="webui")
_PROFILE_LLM_FIELDS = frozenset(LLMConfig.model_fields)
_PATH_RE = re.compile(
    r"^(?:"
    r"secrets\.[\w]+|webui\.[\w]+|[\w]+\.[\w]+"
    r"|mcp\.servers\[\d+\]\.[\w]+"
    r"|profiles\.items\[\d+\]\.(?:id|name|llm\.[\w]+)"
    r"|profiles\.role_presets\[\d+\]\.(?:id|name|roles\.[\w]+)"
    r"|profiles\.active"
    r"|profiles\.bindings\[\d+\]\.(?:group|preset)"
    r")$"
)
_PROFILES_HEADER = """\
# ----------------------------------------------------------------------------
# 模型配置（由控制台维护）：模型预设 + 角色配置预设 + 群绑定
#   items[]          模型预设：provider / model / key / 温度 / 思考档位
#   role_presets[]   角色配置预设：一套「模型组合」，每个角色指向一个模型预设
#   active           进程生效的组合；留空 = 上面的 llm 段
#   bindings[].preset  群绑哪一套角色组合；调用失败由链尾的默认模型接手
#   在控制台「模型配置 / 群聊管理」页保存会重写本段，段外内容不受影响
# ----------------------------------------------------------------------------"""


def _issue(text: str, level: str) -> dict[str, str]:
    """把 ``"mcp.servers[0].url：必填"`` 拆成可定位的 ``{path, message}``。

    pydantic 的 ``loc`` 是点号分隔的（``mcp.servers.0.url``），这里归一成
    界面使用的方括号下标，否则服务端字段的错误挂不到任何输入框上。
    """
    head, sep, tail = text.partition("：")
    path = re.sub(r"\.(\d+)\.", r"[\1].", head.strip())
    if sep and _PATH_RE.match(path):
        return {"path": path, "message": tail.strip() or text, "level": level}
    return {"path": "", "message": text, "level": level}


def _mask(value: str) -> dict[str, Any]:
    """密钥只告诉界面「有没有设置」与「最后四位」，不回传原文。"""
    text = value or ""
    if not text:
        return {"set": False, "hint": ""}
    hint = f"尾号 {text[-4:]}" if len(text) >= 8 else "已设置"
    return {"set": True, "hint": hint}


def _profile_choices(raw: dict[str, Any]) -> list[dict[str, str]]:
    """「学习模型配置」下拉的候选：留空 = 顶层模型，其余是 ``profiles.items`` 的 id。

    从原始 yaml 读而不是从运行中的 settings：控制台看到的是文件里的现状，
    刚加进去、还没重载的模型配置也要能选中。
    """
    choices = [{"value": "", "label": "顶层模型"}]
    block = raw.get("profiles")
    items = block.get("items") if isinstance(block, dict) else None
    for entry in items if isinstance(items, list) else ():
        if not isinstance(entry, dict):
            continue
        profile_id = str(entry.get("id") or "").strip()
        if not profile_id:
            continue
        name = str(entry.get("name") or "").strip()
        choices.append({"value": profile_id, "label": f"{name}（{profile_id}）" if name else profile_id})
    return choices


def _next_profile_id(used: set[str]) -> str:
    """给新建的模型预设分配 ``p1`` / ``p2``…；只保证本次提交内不重复。"""
    index = 1
    while f"p{index}" in used:
        index += 1
    return f"p{index}"


def _next_preset_id(used: set[str]) -> str:
    """给新建的角色预设分配 ``rp1`` / ``rp2``…；只保证本次提交内不重复。"""
    index = 1
    while f"rp{index}" in used:
        index += 1
    return f"rp{index}"


def _llm_from_raw(raw: dict[str, Any]) -> LLMConfig:
    """从文件里的 ``llm`` 段尽力取一份模型参数（只用于「key 是否复用」判断）。"""
    block = raw.get("llm")
    try:
        return LLMConfig.model_validate(block if isinstance(block, dict) else {})
    except ValidationError:
        return LLMConfig()


class _ProfilesStateMixin:
    """模型预设、角色组合、默认模型视图与测试连接方法集。"""

    @staticmethod
    def _llm_view(llm: dict[str, Any]) -> dict[str, Any]:
        """一套模型参数的展示形态（默认模型卡与配置项共用，明文 key 只给掩码）。"""
        provider, base_url = normalize_legacy_provider(
            str(llm.get("provider") or "openai"),
            str(llm.get("base_url") or ""),
        )
        return {
            "provider": provider,
            "model": str(llm.get("model") or ""),
            "base_url": base_url or "",
            "vision_model": str(llm.get("vision_model") or ""),
            "temperature": llm.get("temperature", 0.3),
            "max_tokens": llm.get("max_tokens", 0),
            "thinking": str(llm.get("thinking") or ""),
            "reasoning_effort": str(llm.get("reasoning_effort") or ""),
            "timeout_s": llm.get("timeout_s", 60.0),
            "max_retries": llm.get("max_retries", 2),
            "proxy_enabled": bool(llm.get("proxy_enabled", False)),
            "proxy": str(llm.get("proxy") or ""),
            "cache": bool(llm.get("cache", False)),
            "cache_ttl_s": llm.get("cache_ttl_s", 3600.0),
            "billing_cache_hit": llm.get("billing_cache_hit"),
            "billing_cache_miss": llm.get("billing_cache_miss"),
            "billing_output": llm.get("billing_output"),
            "billing_offpeak_cache_hit": llm.get("billing_offpeak_cache_hit"),
            "billing_offpeak_cache_miss": llm.get("billing_offpeak_cache_miss"),
            "billing_offpeak_output": llm.get("billing_offpeak_output"),
            "billing_peak_hours": llm.get("billing_peak_hours", ""),
            "billing_peak_days": llm.get("billing_peak_days", ""),
            "api_key": _mask(str(llm.get("api_key") or "")),
        }

    def profiles_view(self) -> dict[str, Any]:
        """模型配置页与群聊管理页的全部数据：文件里的现值 + 掩码 + 问题 + 字段表。

        刻意读**文件**而不是启动期的 :class:`Settings`：保存后不重启也要看到
        刚写进去的内容，否则用户会以为保存失败了。旧写法（``default`` / ``roles``
        / 群绑模型预设）在读的时候折叠成新结构，页面永远只呈现一套形状。
        """
        text, meta = self.read_text()
        raw, parse_error = self._read_parsed()

        block = raw.get("profiles")
        block = block if isinstance(block, dict) else {}
        folded = fold_profiles(block)

        models: list[dict[str, Any]] = []
        for entry in folded["items"]:
            llm = entry.get("llm")
            llm = llm if isinstance(llm, dict) else {}
            models.append(
                {
                    "id": str(entry.get("id") or ""),
                    "name": str(entry.get("name") or ""),
                    **self._llm_view(llm),
                    # 哪个组合的哪个角色在用它——删之前先看这里
                    "used_by": [],
                }
            )
        model_index = {item["id"]: item for item in models}

        role_presets: list[dict[str, Any]] = []
        for entry in folded["role_presets"]:
            preset_id = str(entry.get("id") or "")
            roles = entry.get("roles") if isinstance(entry.get("roles"), dict) else {}
            role_presets.append(
                {
                    "id": preset_id,
                    "name": str(entry.get("name") or ""),
                    "roles": {role: str(roles.get(role) or "").strip() for role in LLM_ROLES},
                    "groups": [],
                }
            )
        preset_index = {item["id"]: item for item in role_presets}

        bindings: list[dict[str, Any]] = []
        for entry in folded["bindings"]:
            group = str(entry.get("group") or "").strip()
            if not group:
                continue
            preset_id = str(entry.get("preset") or "").strip()
            bindings.append({"group": group, "preset": preset_id})
            hit = preset_index.get(preset_id)
            if hit is not None and group not in hit["groups"]:
                hit["groups"].append(group)

        for preset in role_presets:
            for role, model_id in preset["roles"].items():
                if not model_id:
                    continue
                hit = model_index.get(model_id)
                if hit is not None:
                    hit["used_by"].append(
                        {"preset": preset["id"], "name": preset["name"] or preset["id"], "role": role}
                    )

        base_llm = raw.get("llm")
        base_llm = base_llm if isinstance(base_llm, dict) else {}

        issues: list[dict[str, str]] = []
        section = ProfilesSection()
        if not parse_error:
            try:
                section = ProfilesSection.model_validate(folded)
                issues = [_issue(item, "invalid") for item in check_profiles(section, _llm_from_raw(raw))]
            except ValidationError as exc:
                for error in exc.errors():
                    location = ".".join(str(part) for part in (error.get("loc") or ()))
                    issues.append(_issue(f"profiles.{location}：{error.get('msg', '取值非法')}", "invalid"))

        return {
            "ok": True,
            "meta": {**meta, "parse_error": parse_error},
            "models": models,
            # 角色组合：页面上的「角色配置预设」
            "role_presets": role_presets,
            "active": section.active,
            # 生效组合解析出来的角色派发：空串表示落到顶层 llm
            "effective": {role: section.base_roles().get(role) for role in LLM_ROLES},
            "bindings": bindings,
            "role_labels": [{"id": role, "label": ROLE_LABELS[role]} for role in LLM_ROLES],
            # 群绑定只能选「群风格已记录」的群：至少说明这个群有历史、不是凭空填的 id
            "style_groups": self._style_groups(),
            "base": {**self._llm_view(base_llm), "groups": [item["group"] for item in bindings]},
            "fields": describe_profile_fields(),
            "issues": issues,
        }

    def save_profiles(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """校验并整段重写 ``profiles``；其余段落逐字节不动。

        ``api_key`` 的约定：字段**缺省** = 保持原值（界面不回显密钥），
        显式传空串 = 清空（改成复用顶层 key），传非空 = 覆盖。
        """
        with self.lock:
            text, _meta = self.read_text()
            try:
                loaded = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "message": f"当前 config.yaml 无法解析，先手工修好再保存：{exc}",
                }
            raw = loaded if isinstance(loaded, dict) else {}

            existing_block = raw.get("profiles")
            existing_block = existing_block if isinstance(existing_block, dict) else {}
            existing = fold_profiles(existing_block)
            old_models = {
                str(entry["id"]): entry
                for entry in existing["items"]
                if isinstance(entry, dict) and entry.get("id")
            }
            existing_presets = {
                str(entry["id"]) for entry in existing["role_presets"] if isinstance(entry, dict) and entry.get("id")
            }

            # 缺哪个键就保留哪个：接口可以被单独调用（只改生效组合 / 只改绑定），
            # 不能因为请求里没带 models 就把整段删掉。
            replace_models = isinstance(payload.get("models"), list)
            models_payload = payload["models"] if replace_models else existing["items"]
            replace_presets = isinstance(payload.get("role_presets"), list)
            presets_payload = payload["role_presets"] if replace_presets else existing["role_presets"]
            replace_bindings = isinstance(payload.get("bindings"), list)
            bindings_payload = payload["bindings"] if replace_bindings else existing["bindings"]
            active = (
                str(payload.get("active") or "").strip() if "active" in payload else str(existing["active"] or "")
            )

            used: set[str] = set()
            built: list[dict[str, Any]] = []
            for index, entry in enumerate(models_payload):
                if not isinstance(entry, dict):
                    continue
                profile_id = str(entry.get("id") or "").strip() or _next_profile_id(used | set(old_models))
                if profile_id in used:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, {
                        "ok": False,
                        "message": f"模型预设 id 重复：{profile_id}",
                        "issues": [
                            {
                                "path": f"profiles.items[{index}].id",
                                "message": "id 必须唯一",
                                "level": "invalid",
                            }
                        ],
                    }
                used.add(profile_id)

                submitted = entry.get("llm")
                submitted = submitted if isinstance(submitted, dict) else {}
                # 只校验客户端提交的字段；原样透传的旧配置不该因为一条历史拼写错误
                # 让「只改生效组合」这种请求整个失败（pydantic 会忽略未知键）。
                if replace_models:
                    unknown = sorted(set(submitted) - _PROFILE_LLM_FIELDS)
                    if unknown:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "message": f"模型预设 {profile_id} 含未知字段：{', '.join(unknown)}",
                        }
                old = old_models.get(profile_id)
                old_llm = old.get("llm") if isinstance(old, dict) and isinstance(old.get("llm"), dict) else {}
                # 手写的高级字段（stop_sequences / extra_body / join_*）不在界面上，
                # 按 id 合并保留；界面上有的字段以提交值为准（空串表示清空）。
                llm = {**old_llm, **{key: value for key, value in submitted.items() if key in _PROFILE_LLM_FIELDS}}
                built.append(
                    {
                        "id": profile_id,
                        "name": str(entry.get("name") or "").strip() or profile_id,
                        "llm": llm,
                    }
                )

            used_presets: set[str] = set()
            presets: list[dict[str, Any]] = []
            for index, entry in enumerate(presets_payload):
                if not isinstance(entry, dict):
                    continue
                preset_id = str(entry.get("id") or "").strip() or _next_preset_id(used_presets | existing_presets)
                if preset_id in used_presets:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, {
                        "ok": False,
                        "message": f"角色预设 id 重复：{preset_id}",
                        "issues": [
                            {
                                "path": f"profiles.role_presets[{index}].id",
                                "message": "id 必须唯一",
                                "level": "invalid",
                            }
                        ],
                    }
                used_presets.add(preset_id)

                roles_raw = entry.get("roles")
                roles_raw = roles_raw if isinstance(roles_raw, dict) else {}
                if replace_presets:
                    unknown_roles = sorted(set(roles_raw) - set(LLM_ROLES))
                    if unknown_roles:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "message": f"角色预设 {preset_id} 含未知角色：{', '.join(unknown_roles)}",
                        }
                presets.append(
                    {
                        "id": preset_id,
                        "name": str(entry.get("name") or "").strip() or preset_id,
                        "roles": {role: str(roles_raw.get(role) or "").strip() for role in LLM_ROLES},
                    }
                )

            bindings: list[dict[str, Any]] = []
            for entry in bindings_payload:
                if not isinstance(entry, dict):
                    continue
                group = str(entry.get("group") or "").strip()
                preset_id = str(entry.get("preset") or "").strip()
                if not group:
                    continue
                bindings.append({"group": group, "preset": preset_id})

            try:
                section = ProfilesSection.model_validate(
                    {"items": built, "role_presets": presets, "active": active, "bindings": bindings}
                )
            except ValidationError as exc:
                issues = []
                for error in exc.errors():
                    location = ".".join(str(part) for part in (error.get("loc") or ()))
                    issues.append(_issue(f"profiles.{location}：{error.get('msg', '取值非法')}", "invalid"))
                return HTTPStatus.UNPROCESSABLE_ENTITY, {
                    "ok": False,
                    "message": "模型配置里有非法项",
                    "issues": issues,
                }

            issues = [_issue(item, "invalid") for item in check_profiles(section, _llm_from_raw(raw))]
            if issues:
                return HTTPStatus.UNPROCESSABLE_ENTITY, {
                    "ok": False,
                    "message": "按启动期的规则校验没通过",
                    "issues": issues,
                }

            # exclude_none：null 在这里等于「用默认」，写出来只是噪声。
            # 空串（例如被清空的 api_key）保留——它表达「不自己填，复用顶层 key」。
            block = render_section("profiles", section.model_dump(exclude_unset=True, exclude_none=True))
            document = ConfigDocument(text)
            document.replace_section("profiles", block, header=_PROFILES_HEADER)
            if not document.changed:
                return HTTPStatus.OK, {"ok": True, "changed": False, "view": self.profiles_view()}

            try:
                backup = write_config(self.config_path, document.text, self.backup_dir)
                self.invalidate_parsed_cache()
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"写盘失败：{exc}"}

            _log.info(
                f"profiles saved path={self.config_path} models={len(section.items)} "
                f"presets={len(section.role_presets)} bindings={len(section.bindings)} "
                f"active={section.active or 'llm'} backup={backup.name if backup else '-'}"
            )
            reload = self._reload()
            return HTTPStatus.OK, {
                "ok": True,
                "changed": True,
                "backup": str(backup) if backup else "",
                "reload": reload,
                "restart_required": not reload.get("ok") or bool(reload.get("restart")),
                # 视图在热更之后再取：模型配置卡要显示刚刚换成的那套
                "view": self.profiles_view(),
            }

    def test_profile(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """用提交值（或已存配置）发一次最小补全，验证端点、密钥与模型能不能通。

        读**文件**而不是运行中的 :class:`Settings`：刚保存、还没重启的配置也要能测。
        提交里的 ``api_key`` 为空 = 沿用原值（这套自己的 key，其次顶层 ``llm.api_key``），
        与界面「留空保持不变」的约定一致。
        """
        target = str(payload.get("id") or "").strip()
        draft = payload.get("llm")
        draft = draft if isinstance(draft, dict) else {}

        raw = self._read_parsed()[0]
        # 顶层 llm 既充当默认模型卡的底稿，也是这套配置没自己 key 时的回落来源
        base_llm = raw.get("llm")
        base_llm = base_llm if isinstance(base_llm, dict) else {}
        base = _llm_from_raw(raw)

        stored: dict[str, Any] = dict(base_llm)
        if target:
            block = raw.get("profiles")
            items = block.get("items") if isinstance(block, dict) else None
            entry = next(
                (
                    item
                    for item in items or []
                    if isinstance(item, dict) and str(item.get("id") or "").strip() == target
                ),
                None,
            )
            if entry is None:
                return HTTPStatus.NOT_FOUND, {"ok": False, "message": f"没有这套模型配置：{target}"}
            entry_llm = entry.get("llm") if isinstance(entry, dict) else None
            stored = dict(entry_llm) if isinstance(entry_llm, dict) else {}
        stored.update({key: value for key, value in draft.items() if key in _PROFILE_LLM_FIELDS})

        try:
            llm = LLMConfig.model_validate(stored)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            where = ".".join(str(part) for part in (first.get("loc") or ()))
            message = f"{where}：{first.get('msg', '取值非法')}" if where else str(first.get("msg") or "取值非法")
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": f"模型参数不合法 · {message}"}

        api_key = (llm.api_key or "").strip() or (base.api_key or "").strip()
        if not api_key:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "没有可用的 API Key：先填这一套的 key，或先填默认模型的 key",
            }
        if not llm.model:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "还没有填模型名"}

        probe_fn = getattr(sys.modules.get("stellar.webui.server"), "chat_probe", chat_probe)
        result = (
            probe_fn(llm, api_key, billing=self.billing) if self.billing is not None else probe_fn(llm, api_key)
        )
        _log.info(
            f"profile probe id={target or 'base'} model={llm.model} endpoint={result.get('endpoint')} "
            f"proxy={'on' if result.get('proxy') else 'off'} ok={result.get('ok')} "
            f"status={result.get('status')} ms={result.get('latency_ms')}"
        )
        return HTTPStatus.OK, result
