"""分群配置：继承、覆盖、恢复，以及落盘形状。

规则只有一条值得反复测：**没写过的字段必须跟着全局走**。
覆盖文件多存一个默认值，全局改了就对这个群失效——这正是「分群配置」最容易
悄悄坏掉的地方。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stellar.config import (
    AmbientConfig,
    BehaviorConfig,
    GroupConfigConflictError,
    GroupConfigError,
    GroupConfigStore,
    group_config_root,
    group_file_stem,
    overridable_fields,
    overridable_sections,
)
from stellar.config.models import TTSConfig, WebSearchConfig


def _store(tmp_path: Path, default: AmbientConfig | None = None) -> GroupConfigStore:
    return GroupConfigStore(tmp_path / "group-config", default or AmbientConfig())


def test_global_default_layout(tmp_path: Path) -> None:
    """分群目录跟着 data 卷走：``data/ambient`` → ``data/group-config``。"""
    assert group_config_root("data/ambient") == Path("data/group-config")
    assert group_config_root("") == Path("data/group-config")


def test_file_name_does_not_leak_group_id(tmp_path: Path) -> None:
    stem = group_file_stem("3E5D8A1F7B2C9E4D6A0F1B3C5D7E9F2A")
    assert len(stem) == 16 and stem.isalnum()
    assert "3E5D8A1F" not in stem
    assert stem == group_file_stem("3E5D8A1F7B2C9E4D6A0F1B3C5D7E9F2A")


def test_without_override_returns_global_object(tmp_path: Path) -> None:
    """没有覆盖时直接返回全局对象本身：热重载是原地改字段，不需要额外的失效通知。"""
    default = AmbientConfig()
    store = _store(tmp_path, default)
    assert store.ambient_for("g-1") is default
    assert store.ambient_for("") is default


def test_override_merges_only_explicit_fields(tmp_path: Path) -> None:
    default = AmbientConfig()
    store = _store(tmp_path, default)
    store.save_ambient("g-1", {"cooldown_s": 300.0})

    cfg = store.ambient_for("g-1")
    assert cfg.cooldown_s == 300.0
    # 没提交的字段继续用全局值
    assert cfg.quota_per_hour == default.quota_per_hour
    assert cfg.quiet_hours == default.quiet_hours


def test_file_records_only_overrides(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save_ambient("g-1", {"quota_per_hour": 1, "names": ["兔兔"]})

    path = store.root / f"{group_file_stem('g-1')}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["group"] == "g-1"
    assert data["ambient"] == {"quota_per_hour": 1, "names": ["兔兔"]}
    assert data["updated_at"] > 0
    assert path.stat().st_mode & 0o777 == 0o600


def test_global_change_reaches_overridden_group(tmp_path: Path) -> None:
    """全局改一个「这个群没覆盖」的字段，该群必须跟着变。"""
    default = AmbientConfig()
    store = _store(tmp_path, default)
    store.save_ambient("g-1", {"quota_per_hour": 2})

    default.cooldown_s = 120.0  # 热重载就是原地改字段
    assert store.ambient_for("g-1").cooldown_s == 120.0
    assert store.ambient_for("g-1").quota_per_hour == 2


def test_clear_restores_inheritance(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save_ambient("g-1", {"cooldown_s": 300.0})
    assert store.groups() == ["g-1"]

    assert store.clear("g-1") is True
    assert store.groups() == []
    assert store.override("g-1") == {}
    assert not (store.root / f"{group_file_stem('g-1')}.json").exists()
    assert store.clear("g-1") is False


def test_empty_values_delete_the_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save_ambient("g-1", {"cooldown_s": 300.0})
    store.save_ambient("g-1", {})
    assert store.groups() == []


def test_rejects_global_only_and_unknown_fields(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for bad in ({"dir": "data/elsewhere"}, {"persist": False}, {"window_size": 99}, {"nope": 1}):
        with pytest.raises(GroupConfigError):
            store.save_ambient("g-1", bad)
    assert store.groups() == []


def test_rejects_invalid_value_without_writing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(GroupConfigError):
        store.save_ambient("g-1", {"cooldown_s": -5})
    assert store.groups() == []
    assert not store.root.exists() or not any(store.root.iterdir())


def test_values_are_normalized_before_storing(tmp_path: Path) -> None:
    """``quiet_hours`` 会被校验器归一成 ``HH:MM-HH:MM``，存的是归一后的值。"""
    store = _store(tmp_path)
    saved = store.save_ambient("g-1", {"quiet_hours": [" 23:00 - 07:00 "]})
    assert saved["quiet_hours"] == ["23:00-07:00"]
    assert store.ambient_for("g-1").quiet_hours == ["23:00-07:00"]


def test_reload_skips_broken_files(tmp_path: Path) -> None:
    root = tmp_path / "group-config"
    root.mkdir(parents=True)
    good = {
        "group": "g-good",
        "ambient": {"cooldown_s": 30, "mystery": 1},
        "updated_at": 1,
    }
    (root / "ok.json").write_text(json.dumps(good), encoding="utf-8")
    (root / "broken.json").write_text("{not json", encoding="utf-8")

    store = GroupConfigStore(root, AmbientConfig())
    assert store.groups() == ["g-good"]
    # 手改出来的未知键被丢掉，不会带进运行期配置
    assert store.override("g-good") == {"cooldown_s": 30}
    assert store.ambient_for("g-good").cooldown_s == 30


def test_missing_group_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(GroupConfigError):
        store.save_ambient("  ", {"cooldown_s": 1.0})


def test_hand_edited_bad_values_are_dropped(tmp_path: Path) -> None:
    """手改文件写错类型或值域：只丢那个字段，其余覆盖照常生效。"""
    root = tmp_path / "group-config"
    root.mkdir(parents=True)
    payload = {
        "group": "g-1",
        "ambient": {
            "names": "兔兔",  # 应该是列表
            "cooldown_s": -5,  # 值域外
            "quota_per_hour": 2,
        },
    }
    (root / "edge.json").write_text(json.dumps(payload), encoding="utf-8")

    store = GroupConfigStore(root, AmbientConfig())
    assert store.override("g-1") == {"quota_per_hour": 2}
    assert store.ambient_for("g-1").quota_per_hour == 2


def test_multi_section_overrides_and_explicit_falsy_values(tmp_path: Path) -> None:
    """支持全部可覆盖段；显式 false / 0 / "" / [] 不会被当作未配置吞掉，列表整体替换。"""
    base = BehaviorConfig(
        ambient=AmbientConfig(enabled=True, names=["阿米娅", "小驴"]),
        reply=BehaviorConfig().reply.model_copy(update={"max_chars": 800, "buttons_enabled": True}),
        web=WebSearchConfig(enabled=True, api_key="k-secret"),
    )
    root = tmp_path / "group-config"
    store = GroupConfigStore(root, base)

    entry = store.patch_group(
        "g-1",
        set_sections={
            "ambient": {"enabled": False, "cooldown_s": 0.0, "names": []},
            "reply": {"max_chars": 0 if False else 320, "buttons_enabled": False},
            "style": {"enabled": False, "join_score_enabled": False},
            "groupkb": {"enabled": False},
        },
    )
    assert entry.version == 1

    resolved = store.resolve("g-1")
    assert resolved.ambient.enabled is False
    assert resolved.ambient.cooldown_s == 0.0
    assert resolved.ambient.names == []
    assert resolved.reply.max_chars == 320
    assert resolved.reply.buttons_enabled is False
    assert resolved.style.enabled is False
    assert resolved.style.join_score_enabled is False
    assert resolved.groupkb.enabled is False
    # 全局配置对象本身保持不变
    assert base.ambient.names == ["阿米娅", "小驴"]

    # 删掉字段即回到继承
    entry2 = store.patch_group(
        "g-1",
        delete_fields={"ambient": ["names", "enabled"], "reply": ["buttons_enabled"]},
        expected_version=1,
    )
    assert entry2.version == 2
    resolved2 = store.resolve("g-1")
    assert resolved2.ambient.names == ["阿米娅", "小驴"]
    assert resolved2.ambient.enabled is True
    assert resolved2.reply.buttons_enabled is True


def test_auto_discovered_sections_and_global_only_guards(tmp_path: Path) -> None:
    """global_only 段与字段一律拒收，tts 只放行当前服务商支持的字段。"""
    secs = set(overridable_sections())
    assert {
        "bot",
        "ambient",
        "style",
        "groupkb",
        "stickers",
        "web",
        "agent",
        "memory",
        "concurrency",
        "reply",
        "images",
        "media",
        "tts",
    } <= secs
    assert "llm" not in secs and "mcp" not in secs
    assert "api_key" not in overridable_fields("web")
    assert "provider" not in overridable_fields("tts")
    assert "api_key" not in overridable_fields("tts")

    base = BehaviorConfig(
        web=WebSearchConfig(enabled=False, api_key="k-web"),
        tts=TTSConfig(enabled=False, provider="deepseek", api_key="k-tts"),
    )
    store = GroupConfigStore(tmp_path / "group-config", base)

    # 拒绝 global_only
    for sec, bad in (("web", {"api_key": "x"}), ("tts", {"provider": "amiya"}), ("style", {"dir": "x"})):
        with pytest.raises(GroupConfigError):
            store.patch_group("g-1", set_sections={sec: bad})

    # tts 仅放行 deepseek 支持的字段
    with pytest.raises(GroupConfigError):
        store.patch_group("g-1", set_sections={"tts": {"speed": 1.2}})

    # 全局关闭但凭据已配置 -> 允许单群开启
    store.patch_group("g-1", set_sections={"web": {"enabled": True}, "tts": {"enabled": True, "voice_id": "v1"}})
    assert store.resolve("g-1").web.enabled is True
    assert store.resolve("g-1").tts.enabled is True
    assert store.resolve("g-1").tts.voice_id == "v1"

    # 没配凭据时拒绝单群打开 web / tts
    no_key_store = GroupConfigStore(tmp_path / "group-config-nokey", BehaviorConfig())
    with pytest.raises(GroupConfigError):
        no_key_store.patch_group("g-1", set_sections={"web": {"enabled": True}})
    with pytest.raises(GroupConfigError):
        no_key_store.patch_group("g-1", set_sections={"tts": {"enabled": True}})

    # 乐观锁版本冲突
    cur_ver = store.version_of("g-1")
    with pytest.raises(GroupConfigConflictError) as exc_info:
        store.patch_group("g-1", set_sections={"ambient": {"cooldown_s": 90.0}}, expected_version=cur_ver + 10)
    assert exc_info.value.actual == cur_ver


def test_resolve_cache_and_revalidate_on_global_change(tmp_path: Path) -> None:
    """resolve 缓存复用合并对象；全局变化后立即失效且 revalidate 清理冲突覆盖。"""
    base = BehaviorConfig(
        ambient=AmbientConfig(join_confidence=0.25, addressed_confidence=0.15),
        tts=TTSConfig(enabled=True, provider="deepseek", api_key="k-tts"),
    )
    store = GroupConfigStore(tmp_path / "group-config", base)
    store.patch_group(
        "g-cache",
        set_sections={
            "ambient": {"cooldown_s": 90.0},
            "tts": {"voice_id": "stella"},
        },
    )

    first = store.resolve("g-cache")
    second = store.resolve("g-cache")
    assert first is second

    # 原地热重载改全局字段后立即失效并反映新默认值
    base.ambient.cooldown_s = 120.0
    base.ambient.join_confidence = 0.05  # 使 addressed_confidence(0.15) 不合法
    third = store.resolve("g-cache")
    assert third is not first

    # 切换全局 tts 服务商为 modelverse（支持 speed，但假设先验证跨段重检）或清理失效字段
    changed = store.revalidate()
    # deepseek -> modelverse 也会在切换后生效；首先检查 ambient 没被误删
    assert "g-cache" not in changed or store.resolve("g-cache").ambient.cooldown_s == 90.0

    # 全局把 tts.provider 改成 amiya 后，deepseek 的 voice_id 不被支持，revalidate 自动剥离
    base.tts.provider = "amiya"
    changed_tts = store.revalidate()
    assert "g-cache" in changed_tts
    assert "tts" not in store.override_sections("g-cache")
