"""模型配置：模型预设、角色组合、群绑定，以及控制台的读写边界。

锁住四条性质：

1. 不配 ``profiles`` 时默认就是顶层 ``llm``；
2. 路由只认群聊，绑定失效/未绑定都退回生效组合，绝不出现「这个群没有模型」；
3. 旧写法（``default`` / ``roles`` / 群绑模型预设）读进来就折成新结构，行为不变；
4. 控制台整段重写 ``profiles``，段外注释逐字节不变，密钥只以掩码出现。
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from stellar.agent.pool import AgentPool
from stellar.config import (
    LLMConfig,
    ProfilesSection,
    Settings,
    check_config,
    check_profiles,
    fold_profiles,
    load_settings,
)
from stellar.config.models import LEGACY_PRESET_ID
from stellar.core.errors import ConfigError
from stellar.webui.server import PageSource, _State
from stellar.webui.yamlpatch import ConfigDocument, render_section

_BASE = """\
# 顶部说明：这份文件的注释比字段值值钱
secrets:
  qq_appid: "102000001"
  qq_client_secret: "secret-value-1234"

llm:
  provider: deepseek
  # 模型凭据
  api_key: "sk-base-12345678"
  model: "deepseek-chat"

mcp:
  servers:
    - name: amiya
      url: "http://127.0.0.1:9000/mcp"

# ---------------------------------------------------------------------------
# style 段（用来检查「段外注释有没有被吃掉」）
# ---------------------------------------------------------------------------
style:
  enabled: false
"""

_PROFILES = """\
profiles:
  items:
    - id: "p1"
      name: "便宜模型"
      llm:
        provider: deepseek
        model: "deepseek-chat"
        temperature: 0.8
        stop_sequences:
          - "\\n\\nAssistant:"
          - "\\n\\nUser:"
    - id: "p2"
      name: "群友专用"
      llm:
        provider: openai
        api_key: "sk-own-9999"
        model: "gpt-4o-mini"
  role_presets:
    - id: "rp-cheap"
      name: "便宜组合"
      roles:
        chat: "p1"
        join_prefilter: "p2"
    - id: "rp-chat"
      name: "群友组合"
      roles:
        chat: "p2"
  active: "rp-cheap"
  bindings:
    - group: "10001"
      preset: "rp-cheap"
    - group: "10002"
      preset: "rp-chat"
"""


def _write(work_dir: Path, body: str) -> Path:
    path = work_dir / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _settings(work_dir: Path, profiles: str = _PROFILES) -> Settings:
    path = _write(work_dir, _BASE + "\n" + profiles)
    return load_settings(config_path=str(path))


# ---------------------------------------------------------------------------
# 加载与解析
# ---------------------------------------------------------------------------


def test_profiles_are_optional(work_dir: Path) -> None:
    """没有 profiles 段时，默认模型仍是顶层 llm，绑定查询返回空。"""
    path = _write(work_dir, _BASE)
    settings = load_settings(config_path=str(path))

    assert settings.profiles.items == []
    assert settings.default_llm() == settings.behavior.llm
    assert settings.llm_for_group("10001")[0] == ""


def test_preset_resolution_and_key_inheritance(work_dir: Path) -> None:
    """生效组合决定默认对话模型；预设内 api_key 留空时复用顶层 key。"""
    settings = _settings(work_dir)

    assert settings.profiles.active == "rp-cheap"
    assert settings.default_llm().model == "deepseek-chat"
    assert settings.default_llm().api_key == "sk-base-12345678"

    assert settings.resolve_llm("p2").api_key == "sk-own-9999"
    assert settings.resolve_llm("p2").api_key != settings.behavior.llm.api_key


def test_group_routing_only_for_groups(work_dir: Path) -> None:
    """群绑定落到组合里的 chat；未绑定的群、私聊都走生效组合。"""
    settings = _settings(work_dir)

    assert settings.llm_for_group("10001")[0] == "p1"
    assert settings.llm_for_group("10002")[0] == "p2"
    # 未绑定的群直接落到生效组合的 chat，不需要再借「空 id = 默认」这一跳
    assert settings.llm_for_group("99999")[0] == "p1"
    assert settings.llm_for_group("99999")[1] == settings.llm_for_role("chat")
    # 顶层 llm 不跟着生效组合变：它是失败回落的最后一档
    assert settings.default_llm() == settings.behavior.llm


def test_profile_name_falls_back_to_id(work_dir: Path) -> None:
    settings = _settings(work_dir)
    assert settings.profile_name("p1") == "便宜模型"
    assert settings.profile_name("") == "默认模型"
    assert settings.profile_name("ghost") == "ghost"


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _config_with(work_dir: Path, profiles: str) -> dict:
    return yaml.safe_load(_BASE + "\n" + profiles)


def test_unknown_active_preset_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('active: "rp-cheap"', 'active: "ghost"')
    missing, invalid, settings = check_config(_config_with(work_dir, body), quiet=True)

    assert settings is None
    assert any(item.startswith("profiles.active") for item in invalid), invalid


def test_binding_to_unknown_preset_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('preset: "rp-chat"', 'preset: "ghost"')
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any(item.startswith("profiles.bindings[1].preset") for item in invalid), invalid


def test_role_pointing_at_unknown_model_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('        chat: "p2"', '        chat: "p9"')
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any("profiles.role_presets[1].roles.chat" in item for item in invalid), invalid


def test_duplicate_profile_id_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('id: "p2"', 'id: "p1"')
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any("profiles.items[1].id" in item and "重复" in item for item in invalid), invalid


def test_duplicate_preset_id_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('id: "rp-chat"', 'id: "rp-cheap"')
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any("profiles.role_presets[1].id" in item and "重复" in item for item in invalid), invalid


def test_duplicate_group_binding_is_reported(work_dir: Path) -> None:
    body = _PROFILES.replace('group: "10002"', 'group: "10001"')
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any("profiles.bindings[1].group" in item and "重复" in item for item in invalid), invalid


def test_profile_key_is_required_when_base_has_none(work_dir: Path) -> None:
    """顶层没有 key、预设里也没填：启动期必须拦下，而不是运行时 401。"""
    body = _BASE.replace('  api_key: "sk-base-12345678"\n', "") + "\n" + _PROFILES
    path = _write(work_dir, body)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=str(path))

    assert any("profiles.items[0].llm.api_key" in item for item in excinfo.value.invalid)


def test_profile_effort_is_checked_per_provider(work_dir: Path) -> None:
    """模型预设按自己的字段校验，非法 reasoning_effort 会被拦下。"""
    body = _PROFILES.replace(
        '        provider: openai\n        api_key: "sk-own-9999"',
        '        provider: gemini\n        api_key: "sk-own-9999"\n        reasoning_effort: "bogus"',
    )
    _missing, invalid, _settings_obj = check_config(_config_with(work_dir, body), quiet=True)

    assert any(
        "items.1.llm.reasoning_effort" in item or "items[1].llm.reasoning_effort" in item for item in invalid
    ), invalid


# ---------------------------------------------------------------------------
# 运行期路由
# ---------------------------------------------------------------------------


def test_agent_pool_routes_and_falls_back() -> None:
    default, cheap, premium = object(), object(), object()
    pool = AgentPool(
        default=default,
        agents={"cheap": cheap, "premium": premium},
        bindings={"g1": "cheap", "g2": "premium"},
        names={"": "默认", "cheap": "便宜"},
    )

    assert pool.resolve("group", "g1").agent is cheap
    assert pool.resolve("group", "g1").name == "便宜"
    assert pool.resolve("group", "g-unknown").agent is default
    # 私聊与频道不看群绑定：拿到的群号即使撞上了也不生效
    assert pool.resolve("direct", "g1").agent is default
    assert pool.resolve("channel", "g1").agent is default


def test_agent_pool_ignores_binding_to_missing_profile() -> None:
    """绑定指向不存在的组（手工改坏的配置）时仍要能回话。"""
    default = object()
    pool = AgentPool(default=default, agents={}, bindings={"g1": "ghost"})

    assert pool.for_group("g1").agent is default


def test_agent_pool_chain_keeps_order_and_appends_default() -> None:
    """兜底链按配置顺序解析，链尾一定补默认模型。"""
    default, cheap, premium = object(), object(), object()
    pool = AgentPool(
        default=default,
        agents={"cheap": cheap, "premium": premium},
        bindings={"g1": ["premium", "cheap"]},
        names={"": "默认", "cheap": "便宜", "premium": "贵"},
    )

    chain = pool.chain_for_group("g1")
    assert [route.profile for route in chain] == ["premium", "cheap", ""]
    assert chain[0].agent is premium
    assert chain[-1].agent is default
    # 首选仍是最前那档
    assert pool.resolve("group", "g1").agent is premium


def test_agent_pool_chain_skips_missing_and_dedupes() -> None:
    default, cheap = object(), object()
    pool = AgentPool(
        default=default,
        agents={"cheap": cheap},
        bindings={"g1": ["ghost", "cheap", "cheap"]},
    )

    assert [route.profile for route in pool.chain_for_group("g1")] == ["cheap", ""]


def test_agent_pool_chain_with_explicit_default_is_not_duplicated() -> None:
    """链里显式写了空 id（默认）：它就是最后一档，不再补一遍。"""
    default, cheap = object(), object()
    pool = AgentPool(default=default, agents={"cheap": cheap}, bindings={"g1": ["cheap", ""]})

    assert [route.profile for route in pool.chain_for_group("g1")] == ["cheap", ""]


def test_agent_pool_accepts_legacy_single_value_binding() -> None:
    """旧配置写 ``bindings={"g1": "cheap"}``：当成只有一档的链。"""
    default, cheap = object(), object()
    pool = AgentPool(default=default, agents={"cheap": cheap}, bindings={"g1": "cheap"})

    assert [route.profile for route in pool.chain_for_group("g1")] == ["cheap", ""]


def test_unbound_group_chain_is_only_default() -> None:
    default = object()
    pool = AgentPool(default=default)
    assert [route.profile for route in pool.chain_for_group("g1")] == [""]


def test_unbound_group_uses_active_preset_but_keeps_default_tail() -> None:
    """未绑定群先试生效组合；顶层 llm 永远排在链尾，是失败回落的最后一档。"""
    default, premium = object(), object()
    pool = AgentPool(default=default, agents={"premium": premium}, active="premium")

    chain = pool.chain_for_group("g-unknown")
    assert [route.profile for route in chain] == ["premium", ""]
    assert chain[0].agent is premium
    assert chain[-1].agent is default

    # 有绑定的群不吃 active：链就是绑定 + 默认
    pool.bindings = {"g1": ("cheap",)}
    pool.agents["cheap"] = cheap = object()
    assert [route.profile for route in pool.chain_for_group("g1")] == ["cheap", ""]
    assert pool.chain_for_group("g1")[0].agent is cheap


# ---------------------------------------------------------------------------
# 角色组合：群绑组合、组合管角色
# ---------------------------------------------------------------------------


def _section(**patch: object) -> ProfilesSection:
    payload: dict = {
        "items": [
            {"id": "p1", "llm": {"model": "cheap"}},
            {"id": "p2", "llm": {"model": "good"}},
            {"id": "p3", "llm": {"model": "mark"}},
        ],
        "role_presets": [
            {"id": "a", "roles": {"chat": "p2"}},
            {"id": "b", "roles": {"chat": "p1"}},
            {"id": "c", "roles": {"join_prefilter": "p3"}},
        ],
        "active": "b",
        "bindings": [{"group": "1", "preset": "a"}],
    }
    payload.update(patch)
    return ProfilesSection.model_validate(payload)


def test_group_chat_uses_its_preset_then_default_model() -> None:
    """群绑的组合只给链首；链尾由 AgentPool 补默认模型，配置里不重复。"""
    section = _section(
        role_presets=[{"id": "a", "roles": {"chat": "p2"}}, {"id": "b", "roles": {"chat": "p1"}}],
        bindings=[{"group": "1", "preset": "a"}],
    )

    assert section.chat_chain_for_group("1") == ["p2"]
    assert section.chat_profile("1") == "p2"
    assert section.preset_of_group("1").id == "a"


def test_group_without_chat_inherits_default_combo() -> None:
    """群绑的组合没写 chat：沿用默认组合的 chat。"""
    section = _section(
        role_presets=[{"id": "a", "roles": {"join_prefilter": "p3"}}],
        active="a",
        bindings=[{"group": "1", "preset": "a"}],
    )

    assert section.chat_chain_for_group("1") == []


def test_group_roles_fall_back_to_default_preset() -> None:
    """群绑的组合只覆盖它写了的角色，其余沿用默认组合。"""
    section = _section()

    assert section.roles_for_group("1").get("chat") == "p2"
    assert section.roles_for_group("1").get("join_prefilter") == ""
    assert section.roles_for_group("unknown").get("chat") == "p1"


def test_binding_without_preset_is_reported() -> None:
    section = _section(bindings=[{"group": "1", "preset": ""}])
    invalid = check_profiles(section, LLMConfig(api_key="k", model="m"))

    assert any("profiles.bindings[0].preset" in item for item in invalid), invalid


# ---------------------------------------------------------------------------
# 旧写法折叠
# ---------------------------------------------------------------------------


def test_legacy_block_is_folded_into_presets() -> None:
    """旧的 default / roles / 群绑模型预设读进来就折成组合，行为完全不变。"""
    section = ProfilesSection.model_validate(
        fold_profiles(
            {
                "default": "p1",
                "items": [{"id": "p1", "llm": {"model": "m"}}, {"id": "p2", "llm": {"model": "n"}}],
                "roles": {"join_prefilter": "p2"},
                "bindings": [{"group": "1", "profiles": ["p2", "p1"]}],
            }
        )
    )

    assert section.active == LEGACY_PRESET_ID
    assert section.base_roles().get("chat") == "p1"
    assert section.base_roles().get("join_prefilter") == "p2"
    # 旧的多档链只保留第一档：折成「只含 chat」的组合，对话模型是 p2
    assert section.chat_chain_for_group("1") == ["p2"]
    assert section.chat_profile("1") == "p2"


def test_folding_is_stable_and_reuses_presets() -> None:
    """同一个模型预设折出来的组合 id 固定，两个群绑它不会造两份。"""
    folded = fold_profiles(
        {
            "items": [{"id": "p1", "llm": {"model": "m"}}],
            "bindings": [{"group": "1", "profile": "p1"}, {"group": "2", "profiles": ["p1"]}],
        }
    )

    assert folded["bindings"] == [
        {"group": "1", "preset": "chat-p1"},
        {"group": "2", "preset": "chat-p1"},
    ]
    assert [item["id"] for item in folded["role_presets"]] == ["chat-p1"]


def test_existing_presets_win_over_legacy_fields() -> None:
    """新结构已经在用的时候，残留的旧字段不该再影响解析。"""
    folded = fold_profiles(
        {
            "items": [{"id": "p1", "llm": {"model": "m"}}],
            "role_presets": [{"id": "a", "roles": {"chat": "p1"}}],
            "active": "a",
            "default": "p1",
            "roles": {"join_prefilter": "p1"},
            "bindings": [{"group": "1", "preset": "a", "profiles": ["p1"]}],
        }
    )

    assert [item["id"] for item in folded["role_presets"]] == ["a"]
    assert folded["bindings"] == [{"group": "1", "preset": "a"}]


# ---------------------------------------------------------------------------
# 控制台：模型配置页的读写
# ---------------------------------------------------------------------------


def _state(path: Path) -> _State:
    return _State(config_path=path, settings=None, started_at=0.0)


def test_profiles_view_masks_keys(work_dir: Path) -> None:
    path = _write(work_dir, _BASE + "\n" + _PROFILES)
    view = _state(path).profiles_view()

    assert view["ok"] is True
    assert view["active"] == "rp-cheap"
    assert [item["id"] for item in view["models"]] == ["p1", "p2"]
    assert view["models"][0]["api_key"] == {"set": False, "hint": ""}
    assert view["models"][1]["api_key"]["hint"] == "尾号 9999"
    assert view["base"]["api_key"]["hint"] == "尾号 5678"
    assert view["base"]["model"] == "deepseek-chat"
    # 默认组合解析出来的角色派发：空串 = 默认模型
    assert view["effective"] == {"chat": "p1", "join_prefilter": "p2"}

    dumped = json.dumps(view, ensure_ascii=False)
    assert "sk-base-12345678" not in dumped
    assert "sk-own-9999" not in dumped


def test_profiles_view_lists_presets_and_usage(work_dir: Path) -> None:
    view = _state(_write(work_dir, _BASE + "\n" + _PROFILES)).profiles_view()

    assert [item["id"] for item in view["role_presets"]] == ["rp-cheap", "rp-chat"]
    assert view["role_presets"][0]["roles"]["chat"] == "p1"
    assert view["role_presets"][1]["groups"] == ["10002"]
    assert view["bindings"] == [
        {"group": "10001", "preset": "rp-cheap"},
        {"group": "10002", "preset": "rp-chat"},
    ]
    # 模型卡要能回答「谁在用它」，删之前先看这里
    used = {(item["preset"], item["role"]) for item in view["models"][0]["used_by"]}
    assert used == {("rp-cheap", "chat")}


def test_profiles_view_folds_legacy_shapes(work_dir: Path) -> None:
    """旧文件在页面上也呈现新结构：不先迁移也能直接编辑。"""
    legacy = """\
profiles:
  default: "p1"
  items:
    - id: "p1"
      llm:
        provider: deepseek
        model: "deepseek-chat"
  roles:
    join_prefilter: "p1"
  bindings:
    - group: "10001"
      profile: "p1"
"""
    view = _state(_write(work_dir, _BASE + "\n" + legacy)).profiles_view()

    assert view["active"] == LEGACY_PRESET_ID
    assert view["bindings"] == [{"group": "10001", "preset": "chat-p1"}]
    assert [item["id"] for item in view["role_presets"]] == [LEGACY_PRESET_ID, "chat-p1"]
    assert view["issues"] == []


def test_profiles_view_lists_style_groups(work_dir: Path) -> None:
    """群绑定只能选群风格已记录的群：数据来自 style 快照，而不是手填 openid。"""
    path = _write(work_dir, _BASE)
    state = _State(config_path=path, settings=None, started_at=0.0)
    state.sources["style"] = PageSource(
        snapshot=lambda: {
            "groups": [
                {"group_id": "GROUP-A", "messages_seen": 120, "level": 1, "level_text": "表层"},
                {"group_id": "GROUP-B", "messages_seen": 30, "level": 0, "level_text": "观察期"},
            ]
        }
    )

    view = state.profiles_view()

    assert [item["id"] for item in view["style_groups"]] == ["GROUP-A", "GROUP-B"]
    assert view["style_groups"][0] == {
        "id": "GROUP-A",
        "messages": 120,
        "level": 1,
        "level_text": "表层",
    }


def test_profiles_view_without_style_source_has_no_group_options(work_dir: Path) -> None:
    view = _State(config_path=_write(work_dir, _BASE), settings=None, started_at=0.0).profiles_view()

    assert view["style_groups"] == []


def test_profiles_view_reports_issues(work_dir: Path) -> None:
    body = _PROFILES.replace('active: "rp-cheap"', 'active: "ghost"')
    path = _write(work_dir, _BASE + "\n" + body)
    view = _state(path).profiles_view()

    assert view["issues"], "坏掉的生效组合必须显示在页面上"
    assert any(issue["path"] == "profiles.active" for issue in view["issues"])


def test_save_profiles_writes_section_and_keeps_comments(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    state = _state(path)

    status, body = state.save_profiles(
        {
            "models": [
                {
                    "id": "p1",
                    "name": "便宜",
                    "llm": {"provider": "deepseek", "model": "deepseek-chat", "temperature": 0.9},
                }
            ],
            "role_presets": [{"id": "rp1", "name": "主力", "roles": {"chat": "p1"}}],
            "active": "rp1",
            "bindings": [{"group": "10001", "preset": "rp1"}],
        }
    )

    assert status == 200 and body["ok"] is True and body["changed"] is True
    text = path.read_text(encoding="utf-8")
    assert "# 顶部说明：这份文件的注释比字段值值钱" in text
    assert "# 模型凭据" in text
    assert "# style 段（用来检查「段外注释有没有被吃掉」）" in text

    saved = yaml.safe_load(text)
    assert saved["profiles"]["items"][0]["llm"]["temperature"] == 0.9
    assert saved["profiles"]["role_presets"][0]["roles"]["chat"] == "p1"
    assert saved["profiles"]["active"] == "rp1"
    assert saved["profiles"]["bindings"] == [{"group": "10001", "preset": "rp1"}]


def test_save_profiles_twice_does_not_duplicate_section(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    state = _state(path)
    payload = {
        "models": [{"id": "p1", "name": "A", "llm": {"model": "deepseek-chat"}}],
        "role_presets": [{"id": "rp1", "name": "组合", "roles": {"chat": "p1"}}],
        "active": "rp1",
        "bindings": [],
    }

    assert state.save_profiles(payload)[0] == 200
    assert state.save_profiles(payload)[0] == 200
    text = path.read_text(encoding="utf-8")
    assert text.count("\nprofiles:") == 1, text


def test_partial_payload_preserves_missing_parts(work_dir: Path) -> None:
    """只提交 active 时，已有模型预设、组合与绑定都不能被清空。"""
    path = _write(work_dir, _BASE + "\n" + _PROFILES)
    state = _state(path)

    status, body = state.save_profiles({"active": "rp-chat"})

    assert status == 200 and body["ok"] is True
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["profiles"]["active"] == "rp-chat"
    assert [item["id"] for item in saved["profiles"]["items"]] == ["p1", "p2"]
    assert [item["id"] for item in saved["profiles"]["role_presets"]] == ["rp-cheap", "rp-chat"]
    assert len(saved["profiles"]["bindings"]) == 2


def test_save_profiles_migrates_legacy_shape(work_dir: Path) -> None:
    """旧文件上做一次保存，写出来就是新结构，且行为不变。"""
    legacy = """\
profiles:
  default: "p1"
  items:
    - id: "p1"
      llm:
        provider: deepseek
        model: "deepseek-chat"
  roles:
    join_prefilter: "p1"
  bindings:
    - group: "10001"
      profile: "p1"
"""
    path = _write(work_dir, _BASE + "\n" + legacy)
    state = _state(path)

    status, body = state.save_profiles({"active": LEGACY_PRESET_ID})

    assert status == 200 and body["ok"] is True and body["changed"] is True
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["profiles"]
    assert "default" not in saved and "roles" not in saved
    assert saved["active"] == LEGACY_PRESET_ID
    assert saved["bindings"] == [{"group": "10001", "preset": "chat-p1"}]
    for preset in saved["role_presets"]:
        assert "profiles" not in preset


def test_save_profiles_keeps_key_when_omitted(work_dir: Path) -> None:
    """界面不回显密钥：没提交 api_key 时保留原值，显式空串才清空。"""
    path = _write(work_dir, _BASE)
    state = _state(path)
    state.save_profiles(
        {
            "models": [
                {"id": "p1", "name": "A", "llm": {"provider": "deepseek", "api_key": "sk-own-1234", "model": "m"}}
            ],
            "bindings": [],
        }
    )
    # 第二次提交故意不带 api_key
    state.save_profiles({"models": [{"id": "p1", "name": "A", "llm": {"model": "m2"}}], "bindings": []})
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["profiles"]["items"][0]["llm"]["api_key"] == "sk-own-1234"

    # 显式空串 = 清空，改用顶层 key
    state.save_profiles({"models": [{"id": "p1", "name": "A", "llm": {"api_key": ""}}], "bindings": []})
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["profiles"]["items"][0]["llm"]["api_key"] == ""


def test_save_profiles_keeps_handwritten_advanced_fields(work_dir: Path) -> None:
    """页面上没有的字段（stop_sequences）按 id 合并保留，不会被保存冲掉。"""
    path = _write(work_dir, _BASE + "\n" + _PROFILES)
    state = _state(path)
    state.save_profiles(
        {
            "models": [{"id": "p1", "name": "改名", "llm": {"model": "deepseek-chat"}}],
            "bindings": [],
        }
    )
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["profiles"]["items"][0]["llm"]["stop_sequences"] == ["\n\nAssistant:", "\n\nUser:"]


def test_save_profiles_rejects_unknown_llm_field(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    state = _state(path)
    status, body = state.save_profiles(
        {
            "models": [{"id": "p1", "name": "A", "llm": {"modle": "typo"}}],
            "bindings": [],
        }
    )

    assert status == 400 and body["ok"] is False
    assert "modle" in body["message"]
    assert "profiles:" not in path.read_text(encoding="utf-8")


def test_save_profiles_rejects_unknown_role(work_dir: Path) -> None:
    """角色名拼错时要当场拦下：写进文件再启动不认，比不保存难查得多。"""
    path = _write(work_dir, _BASE)
    state = _state(path)
    status, body = state.save_profiles(
        {
            "models": [{"id": "p1", "name": "A", "llm": {"model": "m"}}],
            "role_presets": [{"id": "rp1", "roles": {"stiker_learn": "p1"}}],
        }
    )

    assert status == 400 and body["ok"] is False
    assert "stiker_learn" in body["message"]


def test_save_profiles_rejects_invalid_active_without_writing(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    before = path.read_text(encoding="utf-8")
    state = _state(path)

    status, body = state.save_profiles(
        {"active": "ghost", "models": [{"id": "p1", "name": "A", "llm": {"model": "m"}}], "bindings": []}
    )

    assert status == 422 and body["ok"] is False
    assert path.read_text(encoding="utf-8") == before


def test_save_profiles_rejects_role_with_missing_model(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    state = _state(path)

    status, body = state.save_profiles(
        {
            "models": [{"id": "p1", "name": "A", "llm": {"model": "m"}}],
            "role_presets": [{"id": "rp1", "roles": {"chat": "ghost"}}],
            "active": "rp1",
        }
    )

    assert status == 422
    assert any("profiles.role_presets[0].roles.chat" in issue["path"] for issue in body["issues"])


def test_save_profiles_rejects_duplicate_group(work_dir: Path) -> None:
    path = _write(work_dir, _BASE)
    state = _state(path)
    status, body = state.save_profiles(
        {
            "models": [{"id": "p1", "name": "A", "llm": {"model": "m"}}],
            "role_presets": [{"id": "rp1", "roles": {"chat": "p1"}}],
            "bindings": [
                {"group": "10001", "preset": "rp1"},
                {"group": "10001", "preset": "rp1"},
            ],
        }
    )

    assert status == 422
    assert any("bindings[1].group" in issue["path"] for issue in body["issues"])


# ---------------------------------------------------------------------------
# 文本级整段替换
# ---------------------------------------------------------------------------


def test_replace_section_keeps_surrounding_comments() -> None:
    text = "# head\nllm:\n  model: m\n\n# next section\nstyle:\n  enabled: false\n"
    block = render_section("profiles", {"items": [], "role_presets": [], "active": "", "bindings": []})
    document = ConfigDocument(text)
    document.replace_section("profiles", block, header="# generated")

    assert "# head" in document.text
    assert "# next section" in document.text
    data = yaml.safe_load(document.text)
    assert data["profiles"] == {"items": [], "role_presets": [], "active": "", "bindings": []}

    # 再写一次：段落标题不能重复
    document.replace_section("profiles", block.replace("active: ''", "active: p1"), header="# generated")
    assert document.text.count("# generated") == 1
    assert document.text.count("\nprofiles:") == 1


def test_render_section_indents_list_items() -> None:
    block = render_section("profiles", {"items": [{"id": "p1", "llm": {"model": "m"}}]})

    assert "  items:\n    - id: p1\n" in block
    assert yaml.safe_load(block)["profiles"]["items"][0]["id"] == "p1"


# ---------------------------------------------------------------------------
# 连接测试：探测层 + 接口层（密钥永不出现在响应里）
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _FakeOpener:
    """替掉 urllib 的 opener：记录请求并按脚本返回响应或抛错。"""

    def __init__(self, *, body: bytes = b"{}", status: int = 200, error: BaseException | None = None) -> None:
        self.body = body
        self.status = status
        self.error = error
        self.request: object | None = None
        self.timeout: float | None = None

    def open(self, request: object, timeout: float | None = None) -> _FakeResponse:
        self.request = request
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.body, self.status)


def _llm(**kwargs: object) -> LLMConfig:
    payload = {"provider": "deepseek", "api_key": "sk-base-12345678", "model": "deepseek-chat"}
    payload.update(kwargs)
    return LLMConfig.model_validate(payload)


def test_resolve_endpoint_fills_provider_default_and_keeps_suffix() -> None:
    """留空 base_url 落到 provider 默认端点；已经写到 /chat/completions 的不重复拼。"""
    from stellar.webui import probe

    assert probe.resolve_endpoint(_llm(provider="openai", base_url="")) == "https://api.openai.com/v1/chat/completions"
    assert probe.resolve_endpoint(_llm(base_url="https://gw.example.com/v1/")) == (
        "https://gw.example.com/v1/chat/completions"
    )
    assert probe.resolve_endpoint(_llm(base_url="https://gw.example.com/v1/chat/completions")) == (
        "https://gw.example.com/v1/chat/completions"
    )
    # 展示端去掉查询串：base_url 可能把凭据写在 query 里
    assert probe.display_endpoint("https://x.test/v1/chat/completions?key=abc") == "https://x.test/v1/chat/completions"


def test_probe_hits_chat_completions_with_bearer() -> None:
    """探测打在 /chat/completions 上（而不是 /models），并带 Bearer 与极小 max_tokens。"""
    from stellar.webui import probe

    opener = _FakeOpener(body=b'{"model": "deepseek-chat", "choices": [{"message": {"content": ""}}]}')
    result = probe.chat_probe(_llm(), "sk-secret", opener=opener)

    assert result["ok"] is True
    assert result["status"] == 200
    assert result["endpoint"] == "https://api.deepseek.com/v1/chat/completions"
    request = opener.request
    assert isinstance(request, urllib.request.Request)
    assert request.get_header("Authorization") == "Bearer sk-secret"
    assert json.loads(request.data)["max_tokens"] <= 32
    assert "sk-secret" not in json.dumps(result), "探测结果不能回带密钥"


def test_probe_maps_http_status_to_readable_hint() -> None:
    """401 要说「密钥无效」，并把服务端原话带上——排障时唯一有用的信息。"""
    from stellar.webui import probe

    body = io.BytesIO(b'{"error": {"message": "Authentication Fails (invalid api key)"}}')
    error = urllib.error.HTTPError("https://api.deepseek.com/v1/chat/completions", 401, "Unauthorized", {}, body)
    result = probe.chat_probe(_llm(), "sk-bad", opener=_FakeOpener(error=error))

    assert result["ok"] is False
    assert result["status"] == 401
    assert "invalid api key" in result["message"]
    assert "密钥无效" in result["hint"]


def test_probe_reports_unreachable_endpoint() -> None:
    from stellar.webui import probe

    error = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
    result = probe.chat_probe(_llm(), "sk-x", opener=_FakeOpener(error=error))

    assert result["ok"] is False
    assert result["status"] == 0
    assert "连不上端点" in result["hint"]


def test_probe_rejects_non_chat_response() -> None:
    """返回 200 但不是 Chat Completions 结构：多半是 base_url 指错了地方。"""
    from stellar.webui import probe

    result = probe.chat_probe(_llm(), "sk-x", opener=_FakeOpener(body=b"<html>hi</html>"))

    assert result["ok"] is False
    assert "/v1" in result["hint"]


def test_probe_uses_llm_proxy_only_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """代理开关关掉时显式禁用环境代理；打开时才按地址走。"""
    from stellar.webui import probe

    seen: list[dict] = []

    def fake_build_opener(*handlers: object) -> _FakeOpener:
        seen.append(handlers[0].proxies)  # type: ignore[attr-defined]
        return _FakeOpener()

    monkeypatch.setattr(probe.urllib.request, "build_opener", fake_build_opener)
    proxy = "http://127.0.0.1:7890"

    probe.chat_probe(_llm(proxy=proxy, proxy_enabled=False), "sk-x")
    probe.chat_probe(_llm(proxy=proxy, proxy_enabled=True), "sk-x")

    assert seen[0] == {}, "开关关掉时必须显式清空代理，不能退回环境变量"
    assert seen[1] == {"http": proxy, "https": proxy}


def _stub_probe(monkeypatch: pytest.MonkeyPatch, captured: dict, result: dict | None = None) -> None:
    def fake(llm: object, api_key: str, **kwargs: object) -> dict:
        captured.update(llm=llm, api_key=api_key)
        return result or {
            "ok": True,
            "message": "连接正常",
            "hint": "",
            "status": 200,
            "latency_ms": 120,
            "model": "deepseek-chat",
            "endpoint": "https://api.deepseek.com/v1/chat/completions",
            "proxy": "",
        }

    monkeypatch.setattr("stellar.webui.server.chat_probe", fake)


def test_test_profile_uses_stored_key_and_model(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}
    _stub_probe(monkeypatch, captured)
    state = _state(_write(work_dir, _BASE + "\n" + _PROFILES))

    status, body = state.test_profile({"id": ""})

    assert status == 200 and body["ok"] is True
    assert captured["api_key"] == "sk-base-12345678"
    assert captured["llm"].model == "deepseek-chat"


def test_test_profile_prefers_draft_and_inherits_key(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """草稿值优先；这套预设没自己的 key 时回落顶层 key。"""
    captured: dict = {}
    _stub_probe(monkeypatch, captured)
    state = _state(_write(work_dir, _BASE + "\n" + _PROFILES))

    status, body = state.test_profile({"id": "p1", "llm": {"model": "gpt-4o-mini", "base_url": "http://10.0.0.2/v1"}})

    assert status == 200 and body["ok"] is True
    assert captured["api_key"] == "sk-base-12345678"
    assert captured["llm"].model == "gpt-4o-mini"
    assert captured["llm"].base_url == "http://10.0.0.2/v1"

    status, _ = state.test_profile({"id": "p2"})
    assert status == 200
    assert captured["api_key"] == "sk-own-9999"


def test_test_profile_handles_missing_key_and_model(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}
    _stub_probe(monkeypatch, captured)
    body_text = _BASE.replace('  api_key: "sk-base-12345678"\n', "").replace('  model: "deepseek-chat"\n', "")
    state = _state(_write(work_dir, body_text))

    status, body = state.test_profile({"id": ""})

    assert status == 400
    assert "API Key" in body["message"]
    assert "llm" not in captured, "缺密钥时不该发起请求"


def test_test_profile_rejects_unknown_profile(work_dir: Path) -> None:
    state = _state(_write(work_dir, _BASE + "\n" + _PROFILES))

    status, body = state.test_profile({"id": "p9"})

    assert status == 404
    assert "p9" in body["message"]


def test_test_profile_reports_unreachable_as_result(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """端口不通是「测试结果」，不是 500——前端照常用同一个响应渲染。"""
    captured: dict = {}
    _stub_probe(monkeypatch, captured, {"ok": False, "message": "Connection refused", "hint": "连不上端点"})
    state = _state(_write(work_dir, _BASE + "\n" + _PROFILES))

    status, body = state.test_profile({"id": "p2"})

    assert status == 200
    assert body["ok"] is False
    assert body["hint"] == "连不上端点"


def test_probe_targets_gemini_generate_content() -> None:
    """``gemini`` 打的是原生 ``:generateContent``，官方 host 不带 Bearer 头。"""
    from stellar.webui import probe

    opener = _FakeOpener(body=b'{"candidates": [{"content": {"parts": [{"text": "pong"}]}}]}')
    llm = _llm(provider="gemini", base_url="", model="gemini-2.5-pro")

    result = probe.chat_probe(llm, "sk-x", opener=opener)

    assert result["ok"] is True
    assert result["endpoint"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    assert opener.request.get_header("X-goog-api-key") == "sk-x"
    assert opener.request.get_header("Authorization") is None
    payload = json.loads(opener.request.data)
    assert payload["contents"][0]["parts"][0]["text"] == "ping"
    assert "model" not in payload


def test_probe_targets_anthropic_and_responses() -> None:
    from stellar.webui import probe

    anth_opener = _FakeOpener(body=b'{"model": "claude-sonnet", "content": [{"type": "text", "text": "pong"}]}')
    anth = probe.chat_probe(
        _llm(provider="anthropic", base_url="", model="claude-sonnet"), "sk-ant", opener=anth_opener
    )
    assert anth["ok"] is True
    assert anth["endpoint"] == "https://api.anthropic.com/v1/messages"
    assert anth_opener.request.get_header("X-api-key") == "sk-ant"
    assert anth_opener.request.get_header("Anthropic-version") == "2023-06-01"
    assert json.loads(anth_opener.request.data)["max_tokens"] <= 32

    resp_opener = _FakeOpener(body=b'{"model": "gpt-5", "output": [{"type": "message"}]}')
    resp = probe.chat_probe(_llm(provider="responses", base_url="", model="gpt-5"), "sk-resp", opener=resp_opener)
    assert resp["ok"] is True
    assert resp["endpoint"] == "https://api.openai.com/v1/responses"
    assert resp_opener.request.get_header("Authorization") == "Bearer sk-resp"
    assert json.loads(resp_opener.request.data)["input"] == "ping"


def test_profiles_view_normalizes_legacy_providers(work_dir: Path) -> None:
    legacy = (
        _BASE
        + "\nprofiles:\n  items:\n    - id: p1\n      llm:\n        provider: astraflow_gemini\n"
        "        model: gemini-2.5-pro\n"
    )
    view = _state(_write(work_dir, legacy)).profiles_view()

    assert view["base"]["provider"] == "openai"
    assert view["base"]["base_url"] == "https://api.deepseek.com/v1"
    assert view["models"][0]["provider"] == "gemini"
    assert view["models"][0]["base_url"] == "https://api.modelverse.cn/v1beta"


def test_probe_404_hint_depends_on_protocol() -> None:
    """404 的排查方向随协议不同：原生协议要看 /v1beta，其余要看 /v1。"""
    from stellar.webui import probe

    def _404() -> urllib.error.HTTPError:
        return urllib.error.HTTPError("https://x.test", 404, "Not Found", {}, io.BytesIO(b"{}"))

    gemini = probe.chat_probe(
        _llm(provider="gemini", model="gemini-2.5-pro"), "sk-x", opener=_FakeOpener(error=_404())
    )
    openai = probe.chat_probe(_llm(), "sk-x", opener=_FakeOpener(error=_404()))

    assert "/v1beta" in gemini["hint"]
    assert "/v1" in openai["hint"]
