"""分群屏蔽名单：两档语义的存取、落盘形状与容错。

名单是隐私数据：文件名不能带原始 openid，写盘权限必须是 600。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stellar.config import Blocklist, BlocklistError, block_root
from stellar.config.blocklist import block_file_stem


def _store(tmp_path: Path) -> Blocklist:
    return Blocklist(tmp_path / "group-block")


def test_block_root_is_sibling_of_ambient(tmp_path: Path) -> None:
    assert block_root("data/ambient") == Path("data/group-block")
    assert block_root("") == Path("data/group-block")


def test_set_and_read_levels(tmp_path: Path) -> None:
    store = _store(tmp_path)

    entry = store.set_level("g1", "u-1", "ignore")
    assert entry.level == "ignore"
    assert store.level("g1", "u-1") == "ignore"
    assert store.level("g1", "u-2") == ""
    assert store.level("g2", "u-1") == ""

    store.set_level("g1", "u-1", "drop")
    assert store.level("g1", "u-1") == "drop"
    assert [item.user_id for item in store.users("g1")] == ["u-1"]


def test_users_sorted_newest_first(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_level("g1", "u-1", "ignore")
    store.set_level("g1", "u-2", "drop")

    assert [item.user_id for item in store.users("g1")] == ["u-2", "u-1"]


def test_file_shape_and_permissions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_level("g1", "u-1", "drop")

    path = store.root / f"{block_file_stem('g1')}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["group"] == "g1"
    assert data["users"]["u-1"]["level"] == "drop"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "g1" not in path.name


def test_reload_restores_entries(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_level("g1", "u-1", "ignore")

    again = Blocklist(store.root)
    assert again.groups() == ["g1"]
    assert again.level("g1", "u-1") == "ignore"


def test_remove_and_clear(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_level("g1", "u-1", "ignore")
    store.set_level("g1", "u-2", "drop")

    assert store.remove("g1", "u-1") is True
    assert store.remove("g1", "u-1") is False
    assert store.level("g1", "u-1") == ""
    assert store.level("g1", "u-2") == "drop"

    assert store.clear("g1") is True
    assert store.clear("g1") is False
    assert store.groups() == []


def test_rejects_invalid_input(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(BlocklistError):
        store.set_level("g1", "u-1", "mute")
    with pytest.raises(BlocklistError):
        store.set_level("g1", "  ", "ignore")
    with pytest.raises(BlocklistError):
        store.set_level("g1", "u\n1", "ignore")
    with pytest.raises(BlocklistError):
        store.set_level("", "u-1", "ignore")
    assert store.groups() == []


def test_bad_file_entries_are_dropped(tmp_path: Path) -> None:
    root = tmp_path / "group-block"
    root.mkdir()
    (root / "bad.json").write_text(
        json.dumps(
            {
                "group": "g1",
                "users": {
                    "u-ok": {"level": "ignore", "added_at": 1},
                    "u-bad-level": {"level": "mute", "added_at": 2},
                    "": {"level": "drop"},
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "broken.json").write_text("{not json", encoding="utf-8")

    store = Blocklist(root)
    assert store.groups() == ["g1"]
    assert [item.user_id for item in store.users("g1")] == ["u-ok"]
