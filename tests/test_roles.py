"""角色配置预设：模型预设只是参数，谁用它由「组合」决定，群再绑组合。

锁住四条：

1. 角色没在默认组合里写 = 用默认模型，不会误用别人的选择；
2. 群绑定只覆盖 ``chat``，其余角色是进程级的；
3. 旧写法（``roles`` / ``default``）读进来折成组合，升级不改变行为；
4. 表情包打标**不是角色**：固定读 ``stickers.learn_profile``，组合里写了也无效。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from stellar.agent.pool import AgentPool
from stellar.config import (
    ROLE_CHAT,
    ROLE_JOIN_PREFILTER,
    check_profiles,
    load_settings,
)
from stellar.core.errors import ConfigError

_BASE = """\
secrets:
  qq_appid: "102000001"
  qq_client_secret: "secret-value-1234"

llm:
  provider: deepseek
  api_key: "sk-base-12345678"
  model: "deepseek-chat"

mcp:
  servers:
    - name: amiya
      url: "http://127.0.0.1:9000/mcp"
"""

_ITEMS = """\
profiles:
  items:
    - id: "p1"
      name: "便宜"
      llm:
        provider: deepseek
        model: "deepseek-flash"
    - id: "p3"
      name: "贵的"
      llm:
        provider: astraflow_gemini
        model: "gemini-3.8-flash"
"""

_PRIMARY = _ITEMS + """\
  role_presets:
    - id: "main"
      name: "主力"
      roles:
        chat: "p3"
        join_prefilter: "p1"
  active: "main"
  bindings:
    - group: "10001"
      presets: ["main"]
"""


def _load(work_dir: Path, body: str):
    path = work_dir / "config.yaml"
    path.write_text(_BASE + "\n" + body, encoding="utf-8")
    return load_settings(config_path=str(path))


def test_default_preset_drives_each_role(work_dir: Path) -> None:
    settings = _load(work_dir, _PRIMARY)

    assert settings.llm_for_role(ROLE_CHAT).model == "gemini-3.8-flash"
    assert settings.llm_for_role(ROLE_JOIN_PREFILTER).model == "deepseek-flash"
    assert settings.active_preset_name() == "主力"
    assert settings.presets_in_use() == {"p1", "p3"}
    assert check_profiles(settings.profiles, settings.behavior.llm) == []


def test_unbound_role_falls_back_to_default_model(work_dir: Path) -> None:
    """组合里没写的角色用默认模型——后台任务不该被顺带换走。"""
    settings = _load(
        work_dir,
        _ITEMS
        + """\
  role_presets:
    - id: "chat-only"
      roles:
        chat: "p3"
  active: "chat-only"
""",
    )

    assert settings.llm_for_role(ROLE_CHAT).model == "gemini-3.8-flash"
    assert settings.llm_for_role(ROLE_JOIN_PREFILTER).model == "deepseek-chat"


def test_no_preset_means_default_model(work_dir: Path) -> None:
    settings = _load(work_dir, _ITEMS)

    assert settings.profile_for_role(ROLE_CHAT) == ""
    assert settings.llm_for_role(ROLE_CHAT).model == "deepseek-chat"


def test_group_binding_only_overrides_chat(work_dir: Path) -> None:
    """群绑的组合只换该群的对话模型；后台角色仍是进程级的那套。"""
    settings = _load(
        work_dir,
        _ITEMS
        + """\
  role_presets:
    - id: "main"
      roles:
        chat: "p3"
        join_prefilter: "p1"
    - id: "cheap-chat"
      roles:
        chat: "p1"
  active: "main"
  bindings:
    - group: "10001"
      presets: ["main"]
    - group: "10002"
      presets: ["cheap-chat"]
""",
    )

    assert settings.profiles.chat_profile("10002") == "p1"
    assert settings.profiles.chat_profile("10001") == "p3"
    # 角色是进程级的：群绑定不动它们
    assert settings.profile_for_role(ROLE_JOIN_PREFILTER) == "p1"


def test_legacy_roles_are_folded_into_a_preset(work_dir: Path) -> None:
    """旧的 ``roles`` / ``default`` 写法读进来就是一套组合，行为一模一样。"""
    settings = _load(
        work_dir,
        _ITEMS
        + """\
  default: "p1"
  roles:
    join_prefilter: "p3"
""",
    )

    assert settings.profile_for_role(ROLE_CHAT) == "p1"
    assert settings.profile_for_role(ROLE_JOIN_PREFILTER) == "p3"
    assert settings.active_preset_name() == "原有配置"


def test_unknown_role_target_is_rejected(work_dir: Path) -> None:
    """组合指向不存在的模型预设：启动即报错，而不是静默退回默认模型。"""
    with pytest.raises(ConfigError) as caught:
        _load(
            work_dir,
            _ITEMS
            + """\
  role_presets:
    - id: "broken"
      roles:
        join_prefilter: "p9"
  active: "broken"
""",
        )

    assert any("profiles.role_presets[0].roles.join_prefilter" in item for item in caught.value.invalid)


# ---------------------------------------------------------------------------
# 表情包打标：全局唯一，不进角色组合
# ---------------------------------------------------------------------------


def test_sticker_learn_is_not_a_role(work_dir: Path) -> None:
    """组合里写 sticker_learn 会被忽略：它不是角色，界面上也填不了。"""
    settings = _load(
        work_dir,
        _ITEMS
        + """\
  role_presets:
    - id: "main"
      roles:
        chat: "p3"
        sticker_learn: "p1"
  active: "main"
""",
    )

    assert "sticker_learn" not in settings.profiles.base_roles().model_dump()
    assert settings.profile_for_role("sticker_learn") == ""


def test_sticker_model_comes_from_learn_profile(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """打标模型只认 stickers.learn_profile：跟着表情包配置走，不跟组合走。"""
    from stellar import app

    built: list = []
    monkeypatch.setattr(app, "_build_llm", lambda cfg: built.append(cfg) or object())
    settings = _load(
        work_dir,
        _ITEMS
        + """\
  role_presets:
    - id: "main"
      roles:
        chat: "p3"
  active: "main"
stickers:
  enabled: true
  learn_enabled: true
  learn_profile: "p1"
""",
    )

    app._build_sticker_llm(settings)

    assert built[-1].model == "deepseek-flash"
    # 与对话组合无关：组合里的 chat 是 p3
    assert settings.llm_for_role(ROLE_CHAT).model == "gemini-3.8-flash"


def test_sticker_learn_profile_missing_pauses(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """指向不存在的预设时不发请求，学习停下并记一条 warning。"""
    from stellar import app

    called: list = []
    monkeypatch.setattr(app, "_build_llm", lambda cfg: called.append(cfg) or object())
    settings = _load(
        work_dir,
        _ITEMS
        + """\
stickers:
  enabled: true
  learn_enabled: true
  learn_profile: "ghost"
""",
    )

    assert app._build_sticker_llm(settings) is None
    assert called == []


def test_pool_routes_by_role() -> None:
    default, cheap = object(), object()
    pool = AgentPool(
        default=default,
        agents={"p1": cheap},
        names={"": "默认", "p1": "便宜"},
        roles={"join_prefilter": "p1"},
    )

    assert pool.for_role("join_prefilter").agent is cheap
    assert pool.for_role("join_prefilter").name == "便宜"
    # 没配的角色、配了但副本不存在的角色，都退回默认，绝不返回 None
    assert pool.for_role("sticker_learn").agent is default
    assert pool.roles == {"join_prefilter": "p1"}


__all__ = []
