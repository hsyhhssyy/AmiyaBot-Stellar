"""配置控制台测试：只改值、不泄密、校验与启动同一套规则。

三条被锁住的性质：

1. ``config.yaml`` 的注释逐字节不变（文本级补丁，不是 dump 整棵树）；
2. 凭据只以「已设置 · 尾号」出现，明文永不出现在接口响应里；
3. 保存前的校验与 ``load_settings`` 同源（``check_config``）；首次分步配置时，
   未改动段落的既有缺失项不阻塞保存，但仍报告全部待修正项，启动校验保持严格。
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from stellar.config import BehaviorConfig, Secrets, check_config
from stellar.core.billing import BillingStore, day_of
from stellar.core.contracts import RequestContext
from stellar.core.journal import ReplyJournal
from stellar.core.logging import LogRing
from stellar.webui import chat_image
from stellar.webui import server as console
from stellar.webui.logs_api import PREVIEW_CHARS
from stellar.webui.schema import (
    PROFILE_FIELDS,
    SECTIONS,
    describe,
    describe_group_fields,
    field_defaults,
)
from stellar.webui.yamlpatch import (
    ConfigDocument,
    PatchError,
    encode_scalar,
    encode_string,
    write_config,
)


@pytest.fixture(autouse=True)
def _reset_gate() -> None:
    """限流计数是模块级字典，用例之间必须清干净，否则顺序会影响断言。"""
    console._GATE_FAILS.clear()
    yield
    console._GATE_FAILS.clear()


SAMPLE = """\
# 顶部说明：这份文件的注释比字段值值钱
secrets:
  # 机器人
  qq_appid: "102000001"
  qq_client_secret: "secret-value-1234"

llm:
  provider: deepseek
  # 模型凭据
  api_key: "sk-abcdefgh12345678"
  model: "deepseek-flash"

mcp:
  servers:
    - name: amiya
      # 地址必填
      url: "http://127.0.0.1:9000/mcp"
      enabled: true
      timeout_ms: 15000
      max_retry: 3
      # 显式代理，一般留空
      proxy: null

web:
  enabled: false
  # 留空复用模型 key
  api_key: ""

bot:
  # 统一前缀
  prefix: ""
  reply_on_error: true

ambient:
  enabled: true
  # 冷却决定节奏
  cooldown_s: 600
  names: ["阿米娅", "amiya"]
  stop_sequences:
    - "a"
    - "b"

webui:
  enabled: true
  host: 127.0.0.1
  port: 8787
  token: ""
"""


def _write(work_dir: Path, body: str = SAMPLE, name: str = "config.yaml") -> Path:
    path = work_dir / name
    path.write_text(body, encoding="utf-8")
    return path


def _state(path: Path) -> console._State:  # 同包的内部状态，测试直接用
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return console._State(config_path=path, settings=check_config(raw, quiet=True)[2], started_at=0.0)


def _state_with_journal(path: Path, capacity: int = 10) -> tuple[console._State, ReplyJournal]:
    """带回复记录的控制台状态（记录页与控制台首屏都要读它）。"""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    journal = ReplyJournal(capacity=capacity)
    state = console._State(
        config_path=path,
        settings=check_config(raw, quiet=True)[2],
        started_at=0.0,
        journal=journal,
    )
    return state, journal


def _seed(journal: ReplyJournal, text: str = "银灰精二需要什么材料", reply: str = "4 个近卫双芯片") -> dict:
    ctx = RequestContext(text=text, user_id="u-1", nickname="博士", channel="group", channel_id="g-1")
    ctx.session_key = "group:g-1:u-1"
    record = journal.begin(ctx)
    assert record is not None
    record["outbound"]["text"] = reply
    journal.commit(record, ms=1200)
    return record


def _comments(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip().startswith("#")]


# ---------------------------------------------------------------------------
# 文本级补丁：注释与排版
# ---------------------------------------------------------------------------


def test_patch_changes_only_target_lines() -> None:
    """改三个值，注释一行不少、其它行原样保留。"""
    doc = ConfigDocument(SAMPLE)
    doc.set_value("bot", "prefix", "/")
    doc.set_value("ambient", "cooldown_s", 300)
    doc.set_value("secrets", "qq_appid", "999")

    assert _comments(doc.text) == _comments(SAMPLE)
    before = SAMPLE.split("\n")
    after = doc.text.split("\n")
    assert len(before) == len(after)
    changed = [index for index, (a, b) in enumerate(zip(before, after, strict=True)) if a != b]
    assert len(changed) == 3
    assert "prefix: /" in doc.text
    assert "cooldown_s: 300" in doc.text


def test_patch_respects_list_style() -> None:
    """flow 列表保持 flow、block 列表保持 block——不因为改值把排版风格换掉。"""
    doc = ConfigDocument(SAMPLE)
    doc.set_value("ambient", "names", ["阿米娅"])
    assert 'names: ["阿米娅"]' in doc.text

    doc.set_value("ambient", "stop_sequences", ["x", "z"])
    assert "  stop_sequences:\n    - x\n    - z\n" in doc.text


def test_patch_inserts_missing_field() -> None:
    """字段在用户文件里被删过时，改回非默认值要能插进去而不是静默丢弃。"""
    doc = ConfigDocument(SAMPLE)
    doc.set_value("bot", "ignore_bots", False)
    assert "  ignore_bots: false" in doc.text
    assert yaml.safe_load(doc.text)["bot"]["ignore_bots"] is False


def test_patch_raises_for_unknown_section() -> None:
    doc = ConfigDocument(SAMPLE)
    with pytest.raises(PatchError):
        doc.set_value("nope", "key", 1)


def test_patch_servers_add_update_remove() -> None:
    """服务端列表的增删改都要落在正确缩进上，且写回后仍是合法 YAML。"""
    doc = ConfigDocument(SAMPLE)
    doc.set_server_value(0, "url", "http://10.0.0.2:8000/mcp")
    doc.add_server({"name": "wiki", "url": "http://10.0.0.3:8000/mcp", "enabled": False})
    assert doc.server_count() == 2

    doc.set_server_value(1, "max_retry", 5)
    doc.remove_server(1)
    assert doc.server_count() == 1

    data = yaml.safe_load(doc.text)
    assert data["mcp"]["servers"][0]["url"] == "http://10.0.0.2:8000/mcp"
    assert "# 显式代理，一般留空" in doc.text  # 删到的是新项，原注释还在


def test_encode_scalar_roundtrip() -> None:
    """容易被 YAML 误解析的字符串要加引号：布尔词、数字串、空串、含冒号。"""
    cases = ["true", "no", "600", "3.14", "", "a: b", "#hash", "普通文本", "https://x/y"]
    for value in cases:
        assert yaml.safe_load(f"k: {encode_string(value)}") == {"k": value}, value

    assert yaml.safe_load(f"k: {encode_scalar(0.1)}") == {"k": 0.1}
    assert yaml.safe_load(f"k: {encode_scalar(True)}") == {"k": True}


def test_write_config_falls_back_for_bind_mount(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """单文件 bind mount 不允许 rename 覆盖目标：必须退回原地写，否则容器里永远存不上。"""
    path = _write(work_dir)

    def _busy(source: object, target: object) -> None:
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(os, "replace", _busy)
    backup = write_config(path, SAMPLE.replace('prefix: ""', 'prefix: "/"'))

    assert backup is not None and backup.exists()
    assert 'prefix: "/"' in path.read_text(encoding="utf-8")
    assert not list(work_dir.glob(".config.yaml.*.tmp")), "回退路径要清掉临时文件"


def test_write_config_backup_dir(work_dir: Path) -> None:
    """容器里单文件挂载时同目录不持久化：备份目录必须可控。"""
    path = _write(work_dir)
    backup_dir = work_dir / "data" / "config-backup"

    backup = write_config(path, SAMPLE.replace('prefix: ""', 'prefix: "/"'), backup_dir)

    assert backup is not None
    assert backup.parent == backup_dir
    assert backup.read_text(encoding="utf-8") == SAMPLE


def test_write_config_backup_and_mode(work_dir: Path) -> None:
    path = _write(work_dir)
    backup = write_config(path, SAMPLE.replace('prefix: ""', 'prefix: "/"'))

    assert backup is not None and backup.exists()
    assert backup.read_text(encoding="utf-8") == SAMPLE
    assert 'prefix: "/"' in path.read_text(encoding="utf-8")
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, f"含凭据的文件权限应为 600，实际 {oct(mode)}"


# ---------------------------------------------------------------------------
# 字段表：不能漏字段
# ---------------------------------------------------------------------------


def test_schema_covers_every_behavior_field() -> None:
    """``models.py`` 里的每个字段都必须在控制台出现——漏了就等于「网页改不到」。

    接话参数按群配置，字段表由 ``describe_group_fields`` 提供；它和系统配置页的
    字段表合起来要覆盖全部行为字段。
    """
    described = {f"{section['id']}.{field['key']}" for section in describe() for field in section["fields"]}
    described |= {field["path"] for field in describe_group_fields()}
    missing: list[str] = []

    for name, info in BehaviorConfig.model_fields.items():
        if name in ("mcp", "llm"):
            # servers 是列表，由专门的卡片渲染；llm 移到「模型配置」页
            continue
        model = info.annotation
        for key in model.model_fields:  # type: ignore[union-attr]
            if f"{name}.{key}" not in described:
                missing.append(f"{name}.{key}")

    for key in Secrets.model_fields:
        if f"secrets.{key}" not in described:
            missing.append(f"secrets.{key}")

    assert not missing, f"这些字段没有出现在控制台：{missing}"


def test_llm_is_managed_by_model_page() -> None:
    """系统配置不再出现模型段；模型参数由模型配置页的字段表覆盖。"""
    assert "llm" not in {section["id"] for section in describe()}
    keys = {field.key for field in PROFILE_FIELDS}
    assert {"provider", "api_key", "base_url", "model", "temperature", "thinking", "reasoning_effort"} <= keys


def test_search_key_is_a_visible_secret_field() -> None:
    section = next(item for item in describe() if item["id"] == "web")
    field = next(item for item in section["fields"] if item["key"] == "api_key")
    assert field["kind"] == "secret"
    assert field["advanced"] is False
    assert field["show_if"] is None
    assert "DeepSeek" in field["label"]


def test_schema_defaults_are_valid() -> None:
    """字段表里声明的 key 必须都能在模型上取到默认值。"""
    defaults = field_defaults()
    for section in SECTIONS:
        for item in section.fields:
            assert f"{section.id}.{item.key}" in defaults, f"{section.id}.{item.key} 没有默认值"


# ---------------------------------------------------------------------------
# 读取：凭据只给「已设置」
# ---------------------------------------------------------------------------


def test_snapshot_masks_secrets(work_dir: Path) -> None:
    snapshot = _state(_write(work_dir)).snapshot()

    # 模型段已移到「模型配置」页，系统配置快照不再返回它
    assert "llm.api_key" not in snapshot["values"]
    assert "llm.api_key" not in snapshot["secrets"]
    assert snapshot["secrets"]["secrets.qq_client_secret"]["set"] is True
    # 整份响应里不能出现明文
    dumped = json.dumps(snapshot, ensure_ascii=False)
    assert "sk-abcdefgh12345678" not in dumped
    assert "secret-value-1234" not in dumped


def test_snapshot_reports_missing_fields(work_dir: Path) -> None:
    body = SAMPLE.replace('  api_key: "sk-abcdefgh12345678"\n', "")
    snapshot = _state(_write(work_dir, body)).snapshot()
    paths = [issue["path"] for issue in snapshot["issues"]]
    assert "llm.api_key" in paths
    assert snapshot["status"]["config_ok"] is False


def test_snapshot_tolerates_broken_yaml(work_dir: Path) -> None:
    """YAML 坏了也要能把页面打开——修配置的前提是界面还能运行。"""
    path = _write(work_dir, "secrets:\n  qq_appid: [unclosed\n")
    state = console._State(config_path=path, settings=None, boot_error="boom", started_at=0.0)
    snapshot = state.snapshot()
    assert snapshot["meta"]["parse_error"]
    assert snapshot["status"]["boot_error"] == "boom"


# ---------------------------------------------------------------------------
# 保存：校验 → 补丁 → 写盘
# ---------------------------------------------------------------------------


def test_save_only_patches_submitted_fields(work_dir: Path) -> None:
    path = _write(work_dir)
    state = _state(path)

    status, body = state.save({"ambient.cooldown_s": 900}, None, force=False)

    assert status == 200 and body["ok"] is True
    text = path.read_text(encoding="utf-8")
    assert "cooldown_s: 900" in text
    assert 'prefix: ""' in text  # 没提交的字段原样
    assert _comments(text) == _comments(SAMPLE)


def test_save_allows_llm_path_even_though_it_is_hidden(work_dir: Path) -> None:
    """系统配置不显示 llm，但模型配置页的默认模型卡仍要通过同一个保存接口写它。"""
    path = _write(work_dir)
    state = _state(path)

    status, body = state.save({"llm.model": "deepseek-chat"}, None, force=False)

    assert status == 200 and body["ok"] is True
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["llm"]["model"] == "deepseek-chat"


@pytest.mark.parametrize(
    "order",
    [
        ("llm", "secrets", "mcp"),
        ("llm", "mcp", "secrets"),
        ("secrets", "llm", "mcp"),
        ("secrets", "mcp", "llm"),
        ("mcp", "llm", "secrets"),
        ("mcp", "secrets", "llm"),
    ],
)
def test_save_initial_config_in_any_order(work_dir: Path, order: tuple[str, ...]) -> None:
    body = (
        SAMPLE.replace('qq_appid: "102000001"', 'qq_appid: ""')
        .replace('qq_client_secret: "secret-value-1234"', 'qq_client_secret: ""')
        .replace('api_key: "sk-abcdefgh12345678"', 'api_key: ""')
        .replace('model: "deepseek-flash"', 'model: ""')
        .replace('url: "http://127.0.0.1:9000/mcp"', 'url: ""')
    )
    path = _write(work_dir, body)
    state = _state(path)
    values = {
        "llm": {"llm.model": "deepseek-chat", "llm.api_key": "sk-test"},
        "secrets": {"secrets.qq_appid": "102000001", "secrets.qq_client_secret": "test-secret"},
        "mcp": {},
    }

    for index, section in enumerate(order):
        servers = [{"_origin": 0, "url": "http://127.0.0.1:9000/mcp"}] if section == "mcp" else None
        status, body = state.save(values[section], servers, force=False)
        assert status == 200 and body["ok"] is True and body["changed"], body
        updated = yaml.safe_load(path.read_text(encoding="utf-8"))
        missing, invalid, settings = check_config(updated, quiet=True)
        assert body["issues"] == console._collect_issues(missing, invalid)
        assert (settings is not None) == (index == len(order) - 1)

    assert updated["llm"]["model"] == "deepseek-chat"
    assert updated["llm"]["api_key"] == "sk-test"
    assert updated["secrets"]["qq_appid"] == "102000001"
    assert updated["secrets"]["qq_client_secret"] == "test-secret"
    assert updated["mcp"]["servers"][0]["url"] == "http://127.0.0.1:9000/mcp"


def test_save_creates_missing_qq_and_model_sections(work_dir: Path) -> None:
    mcp = SAMPLE[SAMPLE.index("mcp:"):SAMPLE.index("web:")]
    webui = SAMPLE[SAMPLE.index("webui:"):]
    original = mcp + webui
    path = _write(work_dir, original)
    state = _state(path)

    qq = {"secrets.qq_appid": "102000001", "secrets.qq_client_secret": "test-secret"}
    llm = {"llm.model": "deepseek-chat", "llm.api_key": "sk-test"}
    for changes in (qq, llm):
        status, body = state.save(changes, None, force=False)
        assert status == 200 and body["ok"] and body["changed"], body
        assert body["wrote"] == list(changes)

    updated = path.read_text(encoding="utf-8")
    assert updated.startswith(original)
    data = yaml.safe_load(updated)
    assert data["secrets"] == {"qq_appid": "102000001", "qq_client_secret": "test-secret"}
    assert data["llm"] == {"model": "deepseek-chat", "api_key": "sk-test"}


@pytest.mark.parametrize(
    "mcp", ["", "mcp: {} # empty\n", "mcp:\n  auth_token: demo # token\n", "mcp:\n  servers: [] # list\n"]
)
def test_save_creates_first_mcp_server(work_dir: Path, mcp: str) -> None:
    original = "webui:\n  host: 127.0.0.1 # console\n" + mcp
    path = _write(work_dir, original)
    state = _state(path)
    url = "http://127.0.0.1:9000/mcp"

    status, body = state.save({}, [{"url": url}], force=False)

    assert status == 200 and body["ok"] and body["changed"], body
    updated = path.read_text(encoding="utf-8")
    assert _comments(updated) == _comments(original)
    data = yaml.safe_load(updated)
    assert data["mcp"]["servers"][0]["url"] == url
    if "auth_token" in mcp:
        assert data["mcp"]["auth_token"] == "demo"


@pytest.mark.parametrize(
    ("changes", "error_path"),
    [
        ({"llm.model": ""}, "llm.model"),
        ({"llm.max_tokens": -1}, "llm.max_tokens"),
        ({"llm.thinking": "invalid"}, "llm.thinking"),
        ({"webui.host": "0.0.0.0"}, "webui.token"),
    ],
)
def test_save_initial_config_still_rejects_invalid_changes(
    work_dir: Path, changes: dict[str, object], error_path: str
) -> None:
    raw = yaml.safe_load(SAMPLE)
    raw["secrets"]["qq_appid"] = raw["secrets"]["qq_client_secret"] = ""
    raw["mcp"]["servers"][0]["url"] = ""
    path = _write(work_dir, yaml.safe_dump(raw, allow_unicode=True))
    before = path.read_text(encoding="utf-8")
    status, body = _state(path).save(changes, None, force=False)
    assert status == 422 and body["ok"] is False
    assert any(issue["path"] == error_path for issue in body["issues"]), body
    assert not any(issue["path"].startswith("secrets.") for issue in body["issues"])
    assert path.read_text(encoding="utf-8") == before


def test_save_existing_invalid_other_section_still_requires_force(work_dir: Path) -> None:
    raw = yaml.safe_load(SAMPLE)
    raw["ambient"]["cooldown_s"] = -5
    path = _write(work_dir, yaml.safe_dump(raw, allow_unicode=True))
    status, body = _state(path).save({"llm.model": "deepseek-chat"}, None, force=False)
    assert status == 422
    assert any(issue["path"] == "ambient.cooldown_s" for issue in body["issues"])


def test_save_rejects_unknown_path(work_dir: Path) -> None:
    state = _state(_write(work_dir))
    status, body = state.save({"ambient.whatever": 1}, None, force=False)
    assert status == 400
    assert "未知字段" in body["message"]


def test_save_blocks_invalid_config_unless_forced(work_dir: Path) -> None:
    path = _write(work_dir)
    state = _state(path)

    status, body = state.save({"ambient.cooldown_s": -5}, None, force=False)
    assert status == 422
    assert any(issue["path"] == "ambient.cooldown_s" for issue in body["issues"])
    assert "cooldown_s: 600" in path.read_text(encoding="utf-8"), "校验失败时不应写盘"

    status, body = state.save({"ambient.cooldown_s": -5}, None, force=True)
    assert status == 200 and body["ok"] is True
    assert "cooldown_s: -5" in path.read_text(encoding="utf-8")


def test_save_merges_partial_server_payload(work_dir: Path) -> None:
    """前端只提交脏字段（``{_origin: 0, url: ...}``），其余字段用原有值补齐。"""
    path = _write(work_dir)
    state = _state(path)

    status, body = state.save(
        {},
        [{"_origin": 0, "url": "http://10.0.0.9:8080/mcp"}],
        force=False,
    )
    assert status == 200 and body["ok"] is True, body

    server = yaml.safe_load(path.read_text(encoding="utf-8"))["mcp"]["servers"][0]
    assert server["url"] == "http://10.0.0.9:8080/mcp"
    assert server["timeout_ms"] == 15000
    assert server["name"] == "amiya"


def test_save_adds_and_removes_servers(work_dir: Path) -> None:
    path = _write(work_dir)
    state = _state(path)

    added = {
        "_origin": -1,
        "name": "wiki",
        "url": "http://10.0.0.3:8000/mcp",
        "enabled": True,
        "timeout_ms": 8000,
    }
    status, body = state.save({}, [{"_origin": 0}, added], force=False)
    assert status == 200, body
    servers = yaml.safe_load(path.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert [item["name"] for item in servers] == ["amiya", "wiki"]

    # 只交回第一个 -> 第二个被删
    status, body = state.save({}, [{"_origin": 0}], force=False)
    assert status == 200, body
    servers = yaml.safe_load(path.read_text(encoding="utf-8"))["mcp"]["servers"]
    assert [item["name"] for item in servers] == ["amiya"]


def test_save_secret_overwrites_and_clears(work_dir: Path) -> None:
    path = _write(work_dir)
    state = _state(path)

    # 用可选的搜索 key：必填项清空会被校验拦下（那是正确行为，另有用例覆盖）
    status, _ = state.save({"web.api_key": "sk-new-key-9999"}, None, force=False)
    assert status == 200
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["web"]["api_key"] == "sk-new-key-9999"

    status, _ = state.save({"web.api_key": ""}, None, force=False)
    assert status == 200
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["web"]["api_key"] == ""


def test_save_seeded_when_file_absent(work_dir: Path) -> None:
    """config.yaml 不存在时，保存要能按模板创建（首次部署走网页也能起步）。"""
    example = work_dir / "config.yaml.example"
    example.write_text(SAMPLE, encoding="utf-8")
    path = work_dir / "config.yaml"
    state = console._State(config_path=path, settings=None, started_at=0.0)

    assert state.snapshot()["meta"]["seeded_from"] == "config.yaml.example"
    status, body = state.save({"ambient.cooldown_s": 120}, None, force=False)
    assert status == 200, body
    assert path.exists()
    assert "cooldown_s: 120" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 安全：口令与绑定地址
# ---------------------------------------------------------------------------


def test_chat_image_rejects_non_qq_hosts_and_schemes() -> None:
    """图片代理不是开放代理：白名单外的域名、非 http(s)、带凭据的 URL 一律拒绝。"""
    for url in ("https://example.com/a.png", "http://127.0.0.1/a.png"):
        status, body, _mime = chat_image.fetch_image(url)
        assert status == 403
        assert body == b""
    for url in ("", "ftp://gchat.qpic.cn/a.png", "file:///etc/passwd", "not-a-url"):
        status, body, _mime = chat_image.fetch_image(url)
        assert status == 400
        assert body == b""


def test_chat_image_sends_qq_referer_and_returns_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """图床按 Referer 拦直连：代理必须替浏览器带上 QQ 的 Referer。"""

    class _Response:
        headers = {"Content-Type": "image/png; charset=binary", "Content-Length": "4"}

        def read(self, size: int = -1) -> bytes:
            return b"\x89PNG"

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    seen: dict[str, str] = {}

    def _open(request: object, timeout: float = 0) -> _Response:
        seen["url"] = request.full_url
        seen["referer"] = request.headers.get("Referer") or ""
        return _Response()

    monkeypatch.setattr(chat_image, "_opener", SimpleNamespace(open=_open))

    status, body, mime = chat_image.fetch_image("https://gchat.qpic.cn/a.png?term=1")

    assert (status, body, mime) == (200, b"\x89PNG", "image/png")
    assert seen["url"].startswith("https://gchat.qpic.cn/")
    assert "q.qq.com" in seen["referer"]


def test_chat_image_rejects_non_image_content(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Html:
        headers = {"Content-Type": "text/html"}

        def read(self, size: int = -1) -> bytes:
            return b"<html>"

        def __enter__(self) -> _Html:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(chat_image, "_opener", SimpleNamespace(open=lambda *_a, **_k: _Html()))

    status, body, _mime = chat_image.fetch_image("https://multimedia.nt.qq.com.cn/x")
    assert status == 415
    assert body == b""


def test_token_match_is_constant_time_and_strict() -> None:
    assert console.token_matches("abc", "abc") is True
    assert console.token_matches("abc", "abd") is False
    assert console.token_matches("abc", "") is False
    assert console.token_matches("", "") is True


def test_non_loopback_host_requires_token() -> None:
    raw = yaml.safe_load(SAMPLE)
    raw["webui"] = {"enabled": True, "host": "0.0.0.0", "port": 8787, "token": ""}
    missing, invalid, settings = check_config(raw, quiet=True)
    assert settings is None
    assert any("webui.token" in item for item in invalid)

    raw["webui"]["token"] = "s3cret"
    missing, invalid, settings = check_config(raw, quiet=True)
    assert not invalid and settings is not None


# ---------------------------------------------------------------------------
# 控制台与回复记录：只读接口
# ---------------------------------------------------------------------------


def test_snapshot_exposes_record_count(work_dir: Path) -> None:
    state, journal = _state_with_journal(_write(work_dir))
    _seed(journal)
    snapshot = state.snapshot()
    assert snapshot["records"]["count"] == 1
    assert snapshot["records"]["capacity"] == 10


def test_dashboard_reports_features_stats_and_recent(work_dir: Path) -> None:
    state, journal = _state_with_journal(_write(work_dir))
    _seed(journal)

    data = state.dashboard()
    assert data["stats"]["total"] == 1
    assert data["stats"]["avg_ms"] == 1200
    assert {item["name"] for item in data["features"]} >= {"触发", "旁听", "群风格", "联网搜索"}
    assert data["recent"][0]["text"] == "银灰精二需要什么材料"
    assert data["system"]["config_path"].endswith("config.yaml")
    # 控制台首页不再展示模型参数：模型只在这一页之外（模型配置）看
    assert "model" not in data


def test_dashboard_reports_total_billing(work_dir: Path) -> None:
    """首屏的总费用是账单全量求和，今日另给一份。"""
    state, _ = _state_with_journal(_write(work_dir))
    store = BillingStore(work_dir / "billing")
    now = time.time()
    for cost in ("0.0012", "0.0034"):
        store.append({
            "timestamp": now, "day": day_of(now), "cost": cost,
            "billing_status": "known", "status": "success", "attempt": 1, "latency_ms": 10,
            "channel": "group", "channel_id": "g-1", "key_id": "k", "key_label": "K",
            "provider": "deepseek", "model": "deepseek-chat", "purpose": "answer",
            "usage": {}, "pricing": {},
        })
    state.billing = store

    data = state.dashboard()
    assert data["billing"] == {
        "available": True, "total": "0.0046", "requests": 2,
        "today": "0.0046", "today_requests": 2, "unknown": 0, "unpriced": 0,
    }


def test_dashboard_without_billing_reports_unavailable(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))
    assert state.dashboard()["billing"] == {"available": False}


def test_dashboard_survives_missing_settings(work_dir: Path) -> None:
    """救援模式没有 Settings：控制台仍要能开，不能整页 500。"""
    state = console._State(config_path=_write(work_dir), settings=None, boot_error="配置坏了")
    data = state.dashboard()
    assert data["features"] == []
    assert data["system"]["boot_error"] == "配置坏了"


def test_records_list_and_detail(work_dir: Path) -> None:
    state, journal = _state_with_journal(_write(work_dir))
    record = _seed(journal)

    listing = state.records({"limit": ["5"]})
    assert listing["total"] == 1
    assert listing["records"][0]["id"] == record["id"]
    assert listing["records"][0]["reply"] == "4 个近卫双芯片"

    detail = state.record(record["id"])
    assert detail["inbound"]["text"] == "银灰精二需要什么材料"
    assert state.record("不存在的-id") is None


def test_records_filters_and_limits(work_dir: Path) -> None:
    state, journal = _state_with_journal(_write(work_dir))
    _seed(journal, "银灰精二需要什么材料")
    _seed(journal, "随便聊聊")

    only = state.records({"q": ["银灰"]})
    assert only["total"] == 1
    assert state.records({"status": ["error"]})["total"] == 0
    assert len(state.records({"limit": ["1"]})["records"]) == 1


def test_records_without_journal_is_empty(work_dir: Path) -> None:
    state = console._State(config_path=_write(work_dir), settings=None)
    listing = state.records({})
    assert listing["enabled"] is False
    assert listing["records"] == []
    assert state.record("x") is None
    assert state.clear_records() == 0


def test_clear_records_empties_memory(work_dir: Path) -> None:
    state, journal = _state_with_journal(_write(work_dir))
    _seed(journal)
    _seed(journal, "第二条")
    assert state.clear_records() == 2
    assert state.records({})["total"] == 0


# ---------------------------------------------------------------------------
# 运行日志页：内存环与日志文件尾读
# ---------------------------------------------------------------------------


def _log_item(text: str, level: int = logging.INFO, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("stellar.test", level, __file__, 1, text, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def _logs_state(work_dir: Path, capacity: int = 50) -> tuple[console._State, LogRing]:
    """日志页的数据源用独立的内存环：不碰进程全局，也不受其它用例影响。"""
    state = _state(_write(work_dir))
    ring = LogRing(capacity)
    state.log_ring = ring
    return state, ring


def test_logs_page_reads_ring_and_filters(work_dir: Path) -> None:
    state, ring = _logs_state(work_dir)
    ring.append(_log_item("would_join reason=question", session_key="group:1", stage="ambient"))
    ring.append(_log_item("llm timeout after 30s", logging.WARNING, session_key="group:2", stage="llm"))
    ring.append(_log_item("llm failed", logging.ERROR, session_key="group:1", stage="llm"))

    body = state.logs({})
    assert body["ok"] is True and body["source"] == "memory" and body["available"] is True
    assert body["total"] == 3 and body["capacity"] == 50
    assert [item["msg"] for item in body["entries"]] == [
        "llm failed",
        "llm timeout after 30s",
        "would_join reason=question",
    ]
    assert body["stages"] == ["ambient", "llm"]
    assert body["levels"] == {"debug": 0, "info": 1, "warn": 1, "error": 1}
    assert body["level_name"] == "INFO"
    assert body["file"].endswith("stellar.log")

    assert state.logs({"level": ["warn"]})["matched"] == 2
    assert state.logs({"stage": ["llm"]})["matched"] == 2
    assert state.logs({"q": ["timeout"]})["matched"] == 1
    assert state.logs({"session": ["group:1"]})["matched"] == 2
    assert len(state.logs({"limit": ["1"]})["entries"]) == 1
    # 非法级别当作「全部」，不静默返回空列表
    assert state.logs({"level": ["nope"]})["matched"] == 3


def test_logs_page_reads_log_file_tail(work_dir: Path) -> None:
    """文件来源：按 LOG_FORMAT 解析，堆栈这类续行归到上一条。"""
    state, _ = _logs_state(work_dir)
    log_path = work_dir / "stellar.log"
    log_path.write_text(
        "2026-01-02 03:04:05 INFO    stellar.llm session=group:1 stage=llm 收到响应 tokens=12\n"
        "2026-01-02 03:04:06 WARNING stellar.llm session=group:1 stage=llm 重试 attempt=2\n"
        "Traceback (most recent call last):\n"
        "ValueError: 坏掉了\n"
        "2026-01-02 03:04:07 ERROR   stellar.webui session=- stage=webui console bound\n",
        encoding="utf-8",
    )
    state.settings.behavior.logging.file = str(log_path)

    body = state.logs({"source": ["file"]})
    assert body["available"] is True and body["source"] == "file"
    assert body["total"] == 3
    messages = [item["msg"] for item in body["entries"]]
    assert messages[0].startswith("console bound")
    assert "重试" in messages[1] and "ValueError" in messages[1]
    assert body["entries"][1]["level"] == "warn"
    assert body["entries"][0]["session"] == "-"
    assert body["file"] == str(log_path)
    assert state.logs({"source": ["file"], "q": ["ValueError"]})["matched"] == 1


def test_logs_page_file_source_without_file(work_dir: Path) -> None:
    """没配文件、文件还不存在：都要说清楚，而不是报错或假装有内容。"""
    state, _ = _logs_state(work_dir)

    state.settings.behavior.logging.file = str(work_dir / "nope.log")
    missing = state.logs({"source": ["file"]})
    assert missing["available"] is True and missing["entries"] == [] and missing["total"] == 0

    state.settings.behavior.logging.file = ""
    disabled = state.logs({"source": ["file"]})
    assert disabled["available"] is False and disabled["reason"]


def test_logs_page_works_in_rescue_mode(work_dir: Path) -> None:
    """救援模式没有 Settings：内存环照读，文件来源直说不可用。"""
    state = console._State(config_path=_write(work_dir), settings=None, boot_error="配置坏了")
    state.log_ring = LogRing(5)
    state.log_ring.append(_log_item("boot failed", logging.ERROR, stage="config"))

    body = state.logs({})
    assert body["ok"] is True and body["total"] == 1 and body["level_name"] == ""
    assert body["entries"][0]["stage"] == "config"
    assert state.logs({"source": ["file"]})["available"] is False


def test_logs_page_pages_with_offset(work_dir: Path) -> None:
    """懒加载：先给一屏，往下翻用 offset 取更早的行。"""
    state, ring = _logs_state(work_dir)
    for index in range(5):
        ring.append(_log_item(f"第 {index} 条", session_key="group:1", stage="llm"))

    first = state.logs({"limit": ["2"]})
    assert [item["msg"] for item in first["entries"]] == ["第 4 条", "第 3 条"]
    assert first["matched"] == 5

    second = state.logs({"limit": ["2"], "offset": ["2"]})
    assert [item["msg"] for item in second["entries"]] == ["第 2 条", "第 1 条"]
    assert second["matched"] == 5

    past = state.logs({"limit": ["2"], "offset": ["99"]})
    assert past["entries"] == [] and past["matched"] == 5


def test_logs_page_ships_preview_and_fetches_full_text(work_dir: Path) -> None:
    """长正文只发预览；展开时按 id 取全文，堆栈不在列表里传。"""
    state, ring = _logs_state(work_dir)
    ring.append(_log_item("长" * 2000, session_key="group:1", stage="llm"))

    entry = state.logs({})["entries"][0]
    assert entry["clipped"] is True and entry["chars"] == 2000
    assert len(entry["msg"]) == PREVIEW_CHARS

    full = state.log_entry({"id": [entry["id"]]})
    assert full["ok"] is True and len(full["entry"]["msg"]) == 2000

    ring.append(_log_item("短行"))
    short = state.logs({})["entries"][0]
    assert short["clipped"] is False and short["chars"] == 2


def test_logs_page_stack_only_on_demand(work_dir: Path) -> None:
    """堆栈比正文长：列表只报长度，点了才拿。"""
    state, ring = _logs_state(work_dir)
    try:
        raise ValueError("坏掉了")
    except ValueError:
        record = logging.LogRecord("stellar.test", logging.ERROR, __file__, 1, "调用失败", None, None)
        record.exc_info = sys.exc_info()
        record.session_key = "group:1"
        record.stage = "llm"
    ring.append(record)

    entry = state.logs({})["entries"][0]
    assert entry["exc"] == "" and entry["exc_chars"] > 0
    assert "ValueError: 坏掉了" in state.log_entry({"id": [entry["id"]]})["entry"]["exc"]

    assert state.log_entry({"id": ["m999999"]})["ok"] is False
    assert state.log_entry({})["ok"] is False


def test_logs_page_reads_file_entry_by_id(work_dir: Path) -> None:
    """文件来源：id 是字节偏移，取全文从那条开始、到下一行时间戳为止。"""
    state, _ = _logs_state(work_dir)
    log_path = work_dir / "stellar.log"
    log_path.write_text(
        "2026-01-02 03:04:05 INFO    stellar.llm session=group:1 stage=llm " + "长" * 900 + "\n"
        "Traceback (most recent call last):\n"
        "ValueError: 坏掉了\n"
        "2026-01-02 03:04:06 INFO    stellar.llm session=group:1 stage=llm 下一条\n",
        encoding="utf-8",
    )
    state.settings.behavior.logging.file = str(log_path)

    body = state.logs({"source": ["file"], "limit": ["10"]})
    long_entry = [item for item in body["entries"] if "长" in item["msg"]][0]
    assert long_entry["clipped"] is True
    assert len(long_entry["msg"]) == PREVIEW_CHARS

    full = state.log_entry({"source": ["file"], "id": [long_entry["id"]]})
    assert full["ok"] is True
    assert full["entry"]["msg"].count("长") == 900
    assert "ValueError" in full["entry"]["msg"]
    assert "下一条" not in full["entry"]["msg"]

    # 文件滚动/截断后偏移对不上：说清楚，不返回错位文本
    assert state.log_entry({"source": ["file"], "id": ["f999999999"]})["ok"] is False


# ---------------------------------------------------------------------------
# HTTP 层：新接口的鉴权与清空
# ---------------------------------------------------------------------------


def _get(url: str, token: str = "") -> tuple[int, dict]:
    request = urllib.request.Request(url, headers={"X-Stellar-Token": token} if token else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _post(url: str, body: dict, token: str = "") -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Stellar-Token"] = token
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.integration
def test_console_http_routes_and_auth(work_dir: Path) -> None:
    """起一个真的回环服务：路由、鉴权、清空都要在这层验证。

    标记为 integration 只因为离线用例禁止建连接（``_forbid_network``），
    它不依赖任何外部服务。
    """
    state, journal = _state_with_journal(_write(work_dir))
    record = _seed(journal)
    state.sources["kb"] = console.PageSource(
        snapshot=lambda: {"enabled": True, "groups": [{"group_id": "g1"}]},
        reset=lambda group_id: group_id == "g1",
    )
    handle = console._build(state, "127.0.0.1", 0, "s3cret")
    handle.start()
    try:
        assert _get(handle.url + "/api/dashboard")[0] == 401
        assert _get(handle.url + "/api/records")[0] == 401
        assert _get(handle.url + "/api/logs")[0] == 401

        assert _get(handle.url + "/api/logs/entry?id=m1")[0] == 401

        status, body = _get(handle.url + "/api/logs", token="s3cret")
        assert status == 200 and body["ok"] is True and body["source"] == "memory"
        status, body = _get(handle.url + "/api/logs/entry?id=m1", token="s3cret")
        assert status == 200 and body["ok"] in (True, False)

        status, body = _get(handle.url + "/api/dashboard", token="s3cret")
        assert status == 200
        assert body["stats"]["total"] == 1

        status, body = _get(handle.url + f"/api/records/{record['id']}", token="s3cret")
        assert status == 200
        assert body["record"]["outbound"]["text"] == "4 个近卫双芯片"

        status, body = _get(handle.url + "/api/kb", token="s3cret")
        assert status == 200
        assert body["data"]["groups"][0]["group_id"] == "g1"
        status, body = _post(handle.url + "/api/kb/reset", {"group_id": "g1"}, token="s3cret")
        assert status == 200
        assert body["removed"] is True

        missing = urllib.parse.quote("不存在的记录")
        assert _get(handle.url + f"/api/records/{missing}", token="s3cret")[0] == 404

        status, body = _post(handle.url + "/api/records/clear", {}, token="s3cret")
        assert status == 200
        assert body["removed"] == 1
        assert _get(handle.url + "/api/records", token="s3cret")[1]["total"] == 0
    finally:
        handle.close()


@pytest.mark.integration
def test_console_http_rejects_wrong_token(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))
    handle = console._build(state, "127.0.0.1", 0, "s3cret")
    handle.start()
    try:
        status, body = _get(handle.url + "/api/records", token="wrong")
        assert status == 401
        assert body["auth"] is True
    finally:
        handle.close()


def test_gate_locks_source_after_repeated_failures() -> None:
    """连续输错到上限后封禁，口令正确会清空计数。"""
    console._GATE_FAILS.clear()
    try:
        for _ in range(console._GATE_MAX_FAILS - 1):
            assert console.gate_failed("1.2.3.4", now=1000.0) == 0
        assert console.gate_failed("1.2.3.4", now=1000.0) > 0
        assert console.gate_failed("1.2.3.4", now=1001.0) > 0
        # 别的来源不受牵连
        assert console.gate_failed("5.6.7.8", now=1001.0) == 0
        console.gate_reset("1.2.3.4")
        assert console.gate_failed("1.2.3.4", now=1002.0) == 0
        # 解封后重新计数，而不是继续保持封禁
        assert console.gate_failed("1.2.3.4", now=2000.0) == 0
    finally:
        console._GATE_FAILS.clear()


@pytest.mark.integration
def test_console_http_returns_429_after_wrong_password_burst(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))
    handle = console._build(state, "127.0.0.1", 0, "amiya168")
    handle.start()
    try:
        codes = [_get(handle.url + "/api/bootstrap", token="wrong")[0] for _ in range(console._GATE_MAX_FAILS)]
        assert codes[: console._GATE_MAX_FAILS - 1] == [401] * (console._GATE_MAX_FAILS - 1)
        assert codes[-1] == 429
        # 封禁窗口内不带口令的请求直接 429，不再走比对
        assert _get(handle.url + "/api/bootstrap")[0] == 429
    finally:
        handle.close()
        console._GATE_FAILS.clear()


# ---------------------------------------------------------------------------
# 音色管理：provider / key 不到位时不发外网请求
# ---------------------------------------------------------------------------

_TTS_HEAD = """\
secrets:
  qq_appid: "102000001"
  qq_client_secret: "secret-value-1234"

llm:
  provider: deepseek
  api_key: "sk-abcdefgh12345678"
  model: "deepseek-flash"

mcp:
  servers:
    - name: amiya
      url: "http://127.0.0.1:9000/mcp"

tts:
  provider: {provider}
  api_key: {api_key}
"""


def test_voice_routes_need_modelverse(work_dir: Path) -> None:
    """合成方式不是 IndexTTS-2.5 时直接说清楚，不拿别人的 key 去打 ModelVerse。"""
    path = _write(work_dir, _TTS_HEAD.format(provider="amiya", api_key='""'))
    status, body = _state(path).tts_voices()

    assert status == 400
    assert "IndexTTS-2.5" in body["message"]


def test_voice_routes_need_key(work_dir: Path) -> None:
    path = _write(work_dir, _TTS_HEAD.format(provider="modelverse", api_key='""'))
    state = _state(path)

    assert state.tts_voices()[0] == 400
    assert "合成 Key" in state.tts_voices()[1]["message"]
    assert state.create_tts_voice({"audio": "UkZGRg==", "duration_ms": 3000})[0] == 400


def test_voice_create_rejects_bad_audio(work_dir: Path) -> None:
    path = _write(work_dir, _TTS_HEAD.format(provider="modelverse", api_key='"sk-mv"'))
    state = _state(path)

    status, body = state.create_tts_voice({"name": "x", "audio": "不是base64", "duration_ms": 3000})
    assert status == 400
    assert "base64" in body["message"]

    status, body = state.create_tts_voice({"name": "x", "audio": "UkZGRg==", "duration_ms": 0})
    assert status == 400
    assert "时长" in body["message"]




def test_page_without_source_is_unavailable(work_dir: Path) -> None:
    """救援模式或功能未装配：页面要能自己说清楚，而不是回 500。"""
    state, _ = _state_with_journal(_write(work_dir))
    body = state.page("kb")
    assert body["ok"] is True
    assert body["available"] is False
    assert body["data"] == {}
    assert body["reason"]


def test_page_returns_snapshot_and_reset_calls_component(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))
    reset_calls: list[str] = []
    state.sources["style"] = console.PageSource(
        snapshot=lambda: {"enabled": True, "groups": [{"group_id": "g1", "level": 2}]},
        reset=lambda group_id: reset_calls.append(group_id) or True,
    )

    body = state.page("style")
    assert body["available"] is True
    assert body["data"]["groups"][0]["group_id"] == "g1"

    status, payload = state.reset_page("style", "g1")
    assert status == 200
    assert payload["removed"] is True
    assert reset_calls == ["g1"]


def test_reset_requires_group_id_and_handler(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))
    state.sources["kb"] = console.PageSource(snapshot=lambda: {"enabled": True})
    assert state.reset_page("kb", "  ")[0] == 400
    assert state.reset_page("kb", "g1")[0] == 404
    assert state.reset_page("nope", "g1")[0] == 404


def test_page_snapshot_failure_is_reported_not_raised(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))

    def boom() -> dict:
        raise RuntimeError("坏档案")

    state.sources["kb"] = console.PageSource(snapshot=boom)
    body = state.page("kb")
    assert body["ok"] is False
    assert body["available"] is True
    assert "RuntimeError" in body["message"]


def test_reset_handler_failure_returns_500(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))

    def boom(_: str) -> bool:
        raise OSError("磁盘只读")

    state.sources["kb"] = console.PageSource(snapshot=lambda: {}, reset=boom)
    status, payload = state.reset_page("kb", "g1")
    assert status == 500
    assert payload["ok"] is False


def test_style_trait_delete_passes_through(work_dir: Path) -> None:
    """删特征：三个参数齐全才转发给组件，缺一个就 400。"""
    state, _ = _state_with_journal(_write(work_dir))
    calls: list[tuple[str, str, str]] = []
    state.sources["style"] = console.PageSource(
        snapshot=lambda: {"enabled": True},
        drop_trait=lambda group, bucket, value: calls.append((group, bucket, value)) or True,
    )

    status, payload = state.delete_style_trait({"group_id": "g1", "bucket": "fillers", "value": "佬"})
    assert status == 200
    assert payload["removed"] is True
    assert calls == [("g1", "fillers", "佬")]

    assert state.delete_style_trait({"group_id": "g1", "bucket": "fillers"})[0] == 400
    assert state.delete_style_trait({"bucket": "fillers", "value": "佬"})[0] == 400


def test_style_trait_delete_failure_is_reported(work_dir: Path) -> None:
    state, _ = _state_with_journal(_write(work_dir))

    def boom(_group: str, _bucket: str, _value: str) -> bool:
        raise OSError("磁盘只读")

    state.sources["style"] = console.PageSource(snapshot=lambda: {}, drop_trait=boom)
    status, payload = state.delete_style_trait({"group_id": "g1", "bucket": "fillers", "value": "佬"})
    assert status == 500
    assert payload["ok"] is False


def test_style_block_save_replaces_text(work_dir: Path) -> None:
    """存注入文本：空串是「交还自动」，非字符串直接拒。"""
    state, _ = _state_with_journal(_write(work_dir))
    saved: list[tuple[str, str]] = []
    state.sources["style"] = console.PageSource(
        snapshot=lambda: {"enabled": True},
        set_block=lambda group, text: saved.append((group, text)) or True,
    )

    status, payload = state.save_style_block({"group_id": "g1", "text": "这个群说话像打电报。"})
    assert status == 200
    assert payload["manual"] is True

    status, payload = state.save_style_block({"group_id": "g1", "text": ""})
    assert status == 200
    assert payload["manual"] is False
    assert saved == [("g1", "这个群说话像打电报。"), ("g1", "")]

    assert state.save_style_block({"group_id": "g1", "text": 5})[0] == 400
    assert state.save_style_block({"text": "x"})[0] == 400


def test_style_edit_needs_handler(work_dir: Path) -> None:
    """只读装配（没有手改回调）时返回 404，而不是假装成功。"""
    state, _ = _state_with_journal(_write(work_dir))
    state.sources["style"] = console.PageSource(snapshot=lambda: {"enabled": True})
    assert state.delete_style_trait({"group_id": "g1", "bucket": "fillers", "value": "佬"})[0] == 404
    assert state.save_style_block({"group_id": "g1", "text": "x"})[0] == 404


def test_page_detail_is_fetched_only_when_asked(work_dir: Path) -> None:
    """列表不带正文：只有带 group 的请求才附详情，避免轮询搬大包。"""
    state, _ = _state_with_journal(_write(work_dir))
    asked: list[str] = []

    def detail(group_id: str) -> list[dict]:
        asked.append(group_id)
        return [{"title": "基建排班", "group_id": group_id}]

    state.sources["kb"] = console.PageSource(
        snapshot=lambda: {"enabled": True, "groups": [{"group_id": "g1"}]},
        detail=detail,
    )

    assert "detail" not in state.page("kb")["data"]
    body = state.page("kb", "g1")
    assert body["data"]["detail"] == {"group_id": "g1", "notes": [{"title": "基建排班", "group_id": "g1"}]}
    assert asked == ["g1"]


def test_tts_form_shows_fields_per_provider() -> None:
    """音色是专用控件；参考音只属于 amiya，语种/语速只属于 modelverse。"""
    from stellar.webui.schema import describe

    section = next(item for item in describe() if item["id"] == "tts")
    fields = {item["key"]: item for item in section["fields"]}

    assert fields["voice_id"]["kind"] == "voice"
    assert fields["voice_id"]["show_if"] is None
    assert list(fields["voice_id"]["options"]) == ["stella", "tide"]
    assert fields["ref_audio_path"]["show_if"] == {"path": "tts.provider", "value": "amiya"}
    assert fields["prompt_text"]["show_if"] == {"path": "tts.provider", "value": "amiya"}
    assert fields["voice_source"]["show_if"] == {"path": "tts.provider", "value": "modelverse"}
    assert fields["language"]["show_if"] == {"path": "tts.provider", "value": "modelverse"}
    assert fields["speed"]["show_if"] == {"path": "tts.provider", "value": "modelverse"}
    assert fields["provider"]["show_if"] is None
    assert list(fields["provider"]["options"]) == ["deepseek", "amiya", "modelverse"]
    assert fields["provider"]["dropdown"] is True
    assert fields["provider"]["kind"] == "select"
    assert fields["provider"]["option_labels"] == ["DeepSeek", "Amiya-TTS", "IndexTTS-2.5"]


# ---------------------------------------------------------------------------
# 表情包管理
# ---------------------------------------------------------------------------


def _sticker_source(calls: list, *, empty_update: bool = False) -> console.StickerSource:
    sticker_id = "s_0123456789ab"

    def add(data: bytes, *, source: str) -> str:
        calls.append(("add", data, source))
        return "added"

    def change(action: str, target: str, payload: object = None) -> bool:
        calls.append((action, target, payload))
        return target == sticker_id

    def update_tags(target: str, payload: dict) -> str:
        change("update", target, payload)
        if target != sticker_id:
            return "missing"
        return "empty" if empty_update else "ok"

    return console.StickerSource(
        snapshot=lambda: {"counts": {"ready": 1}, "queue": 2, "pause_reason": "模型不支持图片"},
        page=lambda **kwargs: calls.append(("page", kwargs)) or {"items": [{"id": sticker_id}], "total": 1},
        file=lambda target: (b"GIF89a", "gif") if target == sticker_id else None,
        add=add,
        update_tags=update_tags,
        set_blocked=lambda target, reason: change("block", target, reason),
        unblock=lambda target: change("unblock", target),
        delete=lambda target: change("delete", target),
        relearn=lambda target: change("relearn", target),
        relearn_all=lambda: calls.append(("relearn-all",)) or 3,
        export=lambda: b"PK archive",
        clear=lambda: calls.append(("clear",)) or 1,
    )


def _multipart(files: list[bytes]) -> tuple[str, bytes]:
    boundary = "stellar-test-upload"
    chunks = []
    for index, body in enumerate(files):
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{index}.txt"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n'.encode() + body + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _sticker_handler(state: console._State, path: str, *, body: bytes = b"", headers: dict | None = None):
    handler = console._Handler.__new__(console._Handler)
    handler.server = SimpleNamespace(state=state, token="s3cret")
    handler.path = path
    handler.headers = Message()
    for key, value in (headers or {}).items():
        handler.headers[key] = str(value)
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    handler.responses = []
    handler.response_headers = {}
    handler.send_response = lambda status: handler.responses.append(status)
    handler.send_header = lambda key, value: handler.response_headers.update({key: value})
    handler.end_headers = lambda: None
    return handler


def test_sticker_page_and_stats_use_injected_source(work_dir: Path) -> None:
    calls: list = []
    state = _state(_write(work_dir))
    assert state.sticker_page({})["available"] is False
    state.stickers = _sticker_source(calls)
    body = state.sticker_page({"offset": ["-3"], "limit": ["900"], "status": ["ready"], "q": ["开心"]})
    assert body["ok"] is True and body["total"] == 1
    assert calls[-1] == ("page", {"offset": 0, "limit": 200, "status": "ready", "q": "开心"})
    assert state.sticker_page({}, stats=True)["pause_reason"] == "模型不支持图片"


def test_sticker_import_checks_file_heads_and_limits(work_dir: Path) -> None:
    calls: list = []
    state = _state(_write(work_dir))
    state.stickers = _sticker_source(calls)
    content_type, body = _multipart([
        b"GIF89a image", b"\x89PNG\r\n\x1a\n image", b"\xff\xd8\xff image", b"RIFF1234WEBP image",
        b"not an image", b"GIF89a" + b"a" * console.MAX_STICKER_BYTES,
    ])
    status, result = state.sticker_import(content_type, body)
    assert status == 200
    assert result == {"ok": True, "added": 4, "duplicate": 0, "blocked": 0, "invalid": 2, "full": 0}
    assert len(calls) == 4
    assert all(call[2] == "import" for call in calls)
    calls.clear()
    assert state.sticker_import(*_multipart([b"GIF89a"] * 51))[0] == 400
    assert calls == []
    assert state.sticker_import("application/zip", b"PK zip")[0] == 400
    assert state.sticker_import("multipart/form-data; boundary=x", b"broken")[0] == 400


def test_sticker_import_reports_service_outcomes(work_dir: Path) -> None:
    from dataclasses import replace

    state = _state(_write(work_dir))
    outcomes = iter(("added", "duplicate", "blocked", "invalid", "full"))
    state.stickers = replace(_sticker_source([]), add=lambda data, **kwargs: next(outcomes))
    code, result = state.sticker_import(*_multipart([b"GIF89a"] * 5))
    assert code == 200
    assert all(result[key] == 1 for key in ("added", "duplicate", "blocked", "invalid", "full"))


def test_sticker_actions_validate_and_delegate(work_dir: Path) -> None:
    calls: list = []
    state = _state(_write(work_dir))
    state.stickers = _sticker_source(calls)
    sticker_id = "s_0123456789ab"
    for action in ("update", "block", "unblock", "delete", "relearn"):
        assert state.sticker_action(action, {"id": sticker_id, "meaning": "开心", "pinned": True})[0] == 200
        assert state.sticker_action(action, {"id": "../index.json"})[0] == 400
        assert state.sticker_action(action, {"id": "s_ffffffffffff"})[0] == 404
    assert calls[0] == ("update", sticker_id, {"id": sticker_id, "meaning": "开心", "pinned": True})
    for payload in ({"emotions": "开心"}, {"scenes": [4]}, {"meaning": []}, {"pinned": "yes"}):
        assert state.sticker_action("update", {"id": sticker_id, **payload})[0] == 400
    assert state.sticker_action("clear", {})[0] == 400
    assert state.sticker_action("clear", {"confirm": True}) == (200, {"ok": True, "removed": 1})

    state.stickers = _sticker_source(calls, empty_update=True)
    code, body = state.sticker_action("update", {"id": sticker_id, "meaning": "", "emotions": [], "scenes": []})
    assert code == 400, "清洗后什么都不剩要报 400，不能谎报记录不存在"
    assert "不能同时为空" in body["message"]


def test_sticker_http_auth_file_traversal_and_export(work_dir: Path) -> None:
    state = _state(_write(work_dir))
    state.stickers = _sticker_source([])
    for path in ("/api/stickers", "/api/stickers/stats", "/api/stickers/file/s_0123456789ab", "/api/stickers/export"):
        handler = _sticker_handler(state, path)
        handler.do_GET()
        assert handler.responses == [401]
    handler = _sticker_handler(state, "/api/stickers/file/s_0123456789ab?token=s3cret")
    handler.do_GET()
    assert handler.responses == [200]
    assert handler.wfile.getvalue() == b"GIF89a"
    assert handler.response_headers["Content-Type"] == "image/gif"
    assert handler.response_headers["Cache-Control"] == "no-store"
    for probe in ("../index.json", "%2e%2e%2findex.json", "s_0123456789ab.png", "s_0123456789ab/../../config.yaml"):
        handler = _sticker_handler(state, f"/api/stickers/file/{probe}", headers={"X-Stellar-Token": "s3cret"})
        handler.do_GET()
        assert handler.responses == [404]
    handler = _sticker_handler(state, "/api/stickers/export", headers={"X-Stellar-Token": "s3cret"})
    handler.do_GET()
    assert handler.responses == [200]
    assert handler.response_headers["Content-Type"] == "application/zip"
    assert handler.wfile.getvalue() == b"PK archive"


def test_sticker_http_import_rejects_oversize_before_read(work_dir: Path) -> None:
    state = _state(_write(work_dir))
    state.stickers = _sticker_source([])
    handler = _sticker_handler(state, "/api/stickers/import", headers={
        "X-Stellar-Token": "s3cret", "Content-Length": console.MAX_STICKER_BODY_BYTES + 1,
    })

    class Unreadable:
        def read(self, *args):
            pytest.fail("超限请求不得读流")

    handler.rfile = Unreadable()
    handler.do_POST()
    assert handler.responses == [413]
    for action in ("import", "update", "relearn", "block", "unblock", "delete", "clear"):
        handler = _sticker_handler(state, f"/api/stickers/{action}", body=b"{}", headers={"Content-Length": 2})
        handler.do_POST()
        assert handler.responses == [401]


def test_sticker_http_import_and_action_dispatch(work_dir: Path) -> None:
    calls: list = []
    state = _state(_write(work_dir))
    state.stickers = _sticker_source(calls)
    content_type, body = _multipart([b"GIF89a image"])
    handler = _sticker_handler(state, "/api/stickers/import", body=body, headers={
        "X-Stellar-Token": "s3cret", "Content-Type": content_type, "Content-Length": len(body),
    })
    handler.do_POST()
    assert handler.responses == [200]
    assert json.loads(handler.wfile.getvalue())["added"] == 1
    body = json.dumps({"id": "s_0123456789ab"}).encode()
    handler = _sticker_handler(state, "/api/stickers/relearn", body=body, headers={
        "X-Stellar-Token": "s3cret", "Content-Length": len(body),
    })
    handler.do_POST()
    assert handler.responses == [200]
    assert calls[-1][0] == "relearn"


# ---------------------------------------------------------------------------
# 前端静态资源：路由、缓存与路径穿越
# ---------------------------------------------------------------------------


def _fetch(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


@pytest.mark.integration
def test_console_serves_frontend_assets(work_dir: Path) -> None:
    """控制台前端是一个无构建的静态目录，路由与缓存头都在这一层。"""
    state, _ = _state_with_journal(_write(work_dir))
    handle = console._build(state, "127.0.0.1", 0, "")
    handle.start()
    try:
        status, headers, body = _fetch(handle.url + "/")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert b'<div id="app">' in body

        # index.html 里引用的每个脚本都必须真能取到，否则页面白屏而测试还是绿的
        html = body.decode("utf-8")
        for name in re.findall(r'src="(/assets/[^"]+)"', html):
            code, _, payload = _fetch(handle.url + name)
            assert code == 200, name
            assert payload

        status, headers, _ = _fetch(handle.url + "/assets/js/core.js")
        assert status == 200
        assert headers["Content-Type"].startswith("text/javascript")
        assert headers["Cache-Control"] == "no-cache"
        etag = headers["ETag"]

        status, _, _ = _fetch(handle.url + "/assets/js/core.js", {"If-None-Match": etag})
        assert status == 304

        status, headers, payload = _fetch(handle.url + "/assets/vendor/naive-ui.js", {"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers.get("Content-Encoding") == "gzip"
        assert headers["Vary"] == "Accept-Encoding"
        # 预压缩副本要比原文件小，否则发它没有意义
        assert len(payload) < console.ASSET_DIR.joinpath("vendor/naive-ui.js").stat().st_size

        for probe in ("/assets/%2e%2e/server.py", "/assets/nope.js", "/assets/js"):
            status, _, _ = _fetch(handle.url + probe)
            assert status == 404, probe
    finally:
        handle.close()


def test_learn_profile_uses_dropdown_and_profile_choices(work_dir: Path) -> None:
    """「学习模型配置」是下拉：候选来自 profiles 段，不是手输 id。

    手输 id 会写出「未知 ID」这种只在学习时才报错的配置，而候选本来就在配置文件里。
    """
    body = SAMPLE + """
profiles:
  default: ""
  items:
    - id: p1
      name: "Google官方"
    - id: p2
  bindings: []
"""
    snapshot = _state(_write(work_dir, body)).snapshot()

    assert snapshot["profileChoices"] == [
        {"value": "", "label": "顶层模型"},
        {"value": "p1", "label": "Google官方（p1）"},
        {"value": "p2", "label": "p2"},
    ]
    field = next(
        item
        for section in snapshot["sections"]
        for item in section["fields"]
        if item["path"] == "stickers.learn_profile"
    )
    assert field["kind"] == "select"
    assert field["options_from"] == "profiles", "有 options_from 才不会因为选项少退化成分段按钮"


def test_profile_choices_survive_missing_section(work_dir: Path) -> None:
    """没有 profiles 段时只留「顶层模型」，下拉不能变成空列表。"""
    snapshot = _state(_write(work_dir)).snapshot()
    assert snapshot["profileChoices"] == [{"value": "", "label": "顶层模型"}]


def test_relearn_all_requires_confirm_and_reports_count(work_dir: Path) -> None:
    """整库重学：不确认不动手，确认后返回排队数。"""
    calls: list = []
    state = _state(_write(work_dir))
    state.stickers = _sticker_source(calls)

    assert state.sticker_action("relearn-all", {})[0] == 400
    assert not [item for item in calls if item[0] == "relearn-all"]
    assert state.sticker_action("relearn-all", {"confirm": True}) == (200, {"ok": True, "queued": 3})
    assert ("relearn-all",) in calls


def test_expense_query_defaults_to_disabled_for_legacy_config() -> None:
    raw = yaml.safe_load(SAMPLE)
    assert "system" not in raw

    missing, invalid, settings = check_config(raw, quiet=True)

    assert not missing and not invalid
    assert settings is not None and settings.behavior.system.allow_expense_query is False


def test_save_expense_query_setting(work_dir: Path) -> None:
    original = SAMPLE + "\nsystem: # 系统能力\n"
    path = _write(work_dir, original)
    state = _state(path)

    for enabled in (True, False):
        status, body = state.save({"system.allow_expense_query": enabled}, None, force=False)
        assert status == 200 and body["ok"] and body["changed"], body
        updated = path.read_text(encoding="utf-8")
        assert updated.startswith(original)
        assert yaml.safe_load(updated)["system"] == {"allow_expense_query": enabled}


# ---------------------------------------------------------------------------
# 群聊管理：接话参数从系统配置搬到这里
# ---------------------------------------------------------------------------


def test_ambient_join_fields_live_on_group_page() -> None:
    """系统配置只留进程级旁听参数；开口频率与时机按群配。"""
    ambient = next(section for section in describe() if section["id"] == "ambient")
    assert {field["key"] for field in ambient["fields"]} == {"window_size", "persist", "dir", "max_groups"}

    keys = {field["key"] for field in describe_group_fields()}
    assert {"cooldown_s", "quota_per_hour", "quota_per_day", "join_confidence", "quiet_hours", "names"} <= keys
    assert "window_size" not in keys and "dir" not in keys


def test_group_view_needs_store_for_editing(work_dir: Path) -> None:
    state = _state(_write(work_dir))
    view = state.groups_view()

    assert view["ok"] is True
    assert view["ambient"]["editable"] is False
    assert view["groups"] == []
    # 字段表照常返回：救援模式下也该看得见默认值
    assert view["ambient"]["fields"]


def test_group_overrides_round_trip(work_dir: Path) -> None:
    from stellar.config import AmbientConfig, GroupConfigStore

    path = _write(work_dir)
    state = _state(path)
    state.group_config = GroupConfigStore(work_dir / "group-config", AmbientConfig())

    status, body = state.save_group_ambient({"group": "g-1", "values": {"cooldown_s": 120.0}})
    assert status == 200 and body["overrides"] == {"cooldown_s": 120.0}
    assert [item["id"] for item in body["view"]["groups"]] == ["g-1"]
    assert body["view"]["groups"][0]["override_count"] == 1

    status, detail = state.group_detail("g-1")
    assert status == 200
    assert detail["overrides"] == {"cooldown_s": 120.0}
    assert detail["ambient"]["effective"]["cooldown_s"] == 120.0
    # 只有覆盖的那一项变了，其余仍跟随全局
    assert detail["ambient"]["effective"]["quota_per_hour"] == detail["ambient"]["global"]["quota_per_hour"]
    # 没有群信息目录时只降级这一块，不影响配置
    assert detail["info_error"]

    # 空 values = 恢复全部继承
    status, body = state.save_group_ambient({"group": "g-1", "values": {}})
    assert status == 200 and body["overrides"] == {}
    assert body["view"]["groups"] == []


def test_group_overrides_reject_global_only_and_invalid(work_dir: Path) -> None:
    from stellar.config import AmbientConfig, GroupConfigStore

    state = _state(_write(work_dir))
    state.group_config = GroupConfigStore(work_dir / "group-config", AmbientConfig())

    status, body = state.save_group_ambient({"group": "g-1", "values": {"dir": "x"}})
    assert status == 422 and "dir" in body["message"]

    status, body = state.save_group_ambient({"group": "g-1", "values": {"cooldown_s": -5}})
    assert status == 422 and "cooldown_s" in body["message"]

    status, body = state.save_group_ambient({"group": "", "values": {}})
    assert status == 400


# ---------------------------------------------------------------------------
# 已退群标记与删除群
# ---------------------------------------------------------------------------

BOUND_SAMPLE = SAMPLE + """
profiles:
  items:
    - id: m1
      name: M1
      llm:
        provider: deepseek
        model: "deepseek-chat"
  role_presets:
    - id: p1
      name: P1
      roles:
        chat: m1
  active: p1
  bindings:
    - group: g1
      preset: p1
"""


class _GroupDirectory:
    """控制台线程看到的群目录替身：群名与在群状态都由用例直接给。"""

    error = ""

    def __init__(self, states: dict[str, bool | None]) -> None:
        self._states = states

    def resolve(self, ids):
        return {}, ""

    def membership(self, ids):
        return {item: value for item, value in self._states.items() if item in ids and value is not None}, ""


def test_group_membership_reports_left_group(work_dir: Path) -> None:
    """在群状态单独成接口：列表首屏不等它，标记到了再染红。"""
    from stellar.config import AmbientConfig, GroupConfigStore

    state = _state(_write(work_dir))
    state.group_config = GroupConfigStore(work_dir / "group-config", AmbientConfig())
    state.save_group_ambient({"group": "g1", "values": {"cooldown_s": 60.0}})
    state.group_directory = _GroupDirectory({"g1": False})

    assert state.group_membership(["g1"]) == {"ok": True, "states": {"g1": False}, "error": ""}
    # 列表接口不下结论，避免被网络拖住
    assert state.groups_view()["groups"][0]["in_group"] is None


def test_group_membership_keeps_unknown_unknown(work_dir: Path) -> None:
    """没白名单/超时时判不出来：前端不能把它当「已退群」染红。"""
    from stellar.config import AmbientConfig, GroupConfigStore

    state = _state(_write(work_dir))
    state.group_config = GroupConfigStore(work_dir / "group-config", AmbientConfig())
    state.save_group_ambient({"group": "g1", "values": {"cooldown_s": 60.0}})
    state.group_directory = _GroupDirectory({"g1": None})

    assert state.group_membership(["g1"])["states"] == {}


def test_delete_group_clears_binding_overrides_and_archives(work_dir: Path) -> None:
    from stellar.config import AmbientConfig, GroupConfigStore

    path = _write(work_dir, BOUND_SAMPLE)
    state = _state(path)
    state.group_config = GroupConfigStore(work_dir / "group-config", AmbientConfig())
    state.group_config.save_ambient("g1", {"cooldown_s": 60.0})

    calls: list[tuple[str, str]] = []

    def reset(name):
        return lambda group: calls.append((name, group)) or True

    state.sources.update(
        {
            "style": console.PageSource(snapshot=lambda: {"groups": []}, reset=reset("style")),
            "kb": console.PageSource(snapshot=lambda: {"groups": []}, reset=reset("kb")),
        }
    )

    status, body = state.delete_group({"group": "g1"})

    assert status == 200 and body["ok"] is True
    assert body["unbound"] is True and body["cleared_overrides"] is True
    assert body["view"]["groups"] == []
    assert ("style", "g1") in calls and ("kb", "g1") in calls
    assert state.group_config.groups() == []
    assert "bindings" not in path.read_text(encoding="utf-8") or "g1" not in path.read_text(encoding="utf-8")


def test_delete_group_requires_id(work_dir: Path) -> None:
    state = _state(_write(work_dir))
    status, body = state.delete_group({"group": " "})
    assert status == 400 and body["ok"] is False


# ---------------------------------------------------------------------------
# 屏蔽用户：名单接口与群列表计数
# ---------------------------------------------------------------------------

from stellar.config import Blocklist  # noqa: E402


def _blocked_state(work_dir: Path):
    state = _state(_write(work_dir))
    state.blocklist = Blocklist(work_dir / "group-block")
    return state


def test_group_detail_exposes_blocklist(work_dir: Path) -> None:
    state = _blocked_state(work_dir)
    state.blocklist.set_level("g1", "u-1", "drop")

    status, detail = state.group_detail("g1")

    assert status == 200
    assert detail["blocked"]["levels"] == ["ignore", "drop"]
    assert detail["blocked"]["users"][0]["user_id"] == "u-1"
    assert detail["blocked"]["users"][0]["level"] == "drop"


def test_save_blocked_round_trip(work_dir: Path) -> None:
    state = _blocked_state(work_dir)

    status, body = state.save_blocked({"group": "g1", "user_id": "u-1", "level": "ignore"})
    assert status == 200 and body["ok"] and body["blocked_count"] == 1
    assert body["users"][0]["level"] == "ignore"
    # 只被屏蔽过的群也要出现在列表里
    assert [item["id"] for item in state.groups_view()["groups"]] == ["g1"]

    status, body = state.save_blocked({"group": "g1", "user_id": "u-1", "level": "drop"})
    assert status == 200 and body["users"][0]["level"] == "drop"

    status, body = state.save_blocked({"group": "g1", "user_id": "u-1", "action": "remove"})
    assert status == 200 and body["blocked_count"] == 0
    assert state.blocklist.level("g1", "u-1") == ""


def test_save_blocked_validates(work_dir: Path) -> None:
    state = _blocked_state(work_dir)

    assert state.save_blocked({"group": "g1", "user_id": "u-1", "level": "mute"})[0] == 422
    assert state.save_blocked({"group": "", "user_id": "u-1", "level": "ignore"})[0] == 400
    assert state.save_blocked({"group": "g1", "user_id": "", "level": "ignore"})[0] == 400


def test_delete_group_clears_blocklist(work_dir: Path) -> None:
    state = _blocked_state(work_dir)
    state.blocklist.set_level("g1", "u-1", "ignore")

    status, body = state.delete_group({"group": "g1"})

    assert status == 200 and body["cleared_blocked"] is True
    assert state.blocklist.groups() == []


# ---------------------------------------------------------------------------
# 多段分群配置、版本冲突、观察期、工具调参与信号学习视图
# ---------------------------------------------------------------------------


def test_group_config_multi_section_conflict_and_self_tune_reset(work_dir: Path) -> None:
    from stellar.config import BehaviorConfig, GroupConfigStore
    from stellar.webui.schema import describe_group_sections

    secs = describe_group_sections(tts_provider="deepseek")
    sec_map = {item["id"]: item for item in secs}
    assert "ambient" in sec_map and "reply" in sec_map and "tts" in sec_map
    assert "api_key" not in {f["key"] for f in sec_map["web"]["fields"]}
    assert "speed" not in {f["key"] for f in sec_map["tts"]["fields"]}

    state = _state(_write(work_dir))
    store = GroupConfigStore(work_dir / "group-config", BehaviorConfig())
    state.group_config = store
    state.observe_status = lambda gid: {
        "active": True,
        "seen": 4,
        "target": 10,
        "observe_only": False,
    }

    status, body = state.save_group_config(
        {
            "group": "g-multi",
            "version": 0,
            "set": {
                "ambient": {"observe_follow_style": True},
                "reply": {"max_chars": 500},
            },
        }
    )
    assert status == 200
    assert body["version"] == 1
    assert body["section_overrides"]["reply"] == {"max_chars": 500}

    # 过期版本号 -> 409 conflict
    status_conflict, conflict_body = state.save_group_config(
        {"group": "g-multi", "version": 0, "set": {"reply": {"max_chars": 400}}}
    )
    assert status_conflict == 409
    assert conflict_body["code"] == "conflict"

    # 写入自调节状态后，通过控制台撤销应只清工具字段并保留手工字段
    store.patch_group(
        "g-multi",
        set_sections={"ambient": {"cooldown_s": 900.0}},
        self_tune={
            "profile": {"proactive_level": 0.25},
            "managed_fields": ["ambient.cooldown_s"],
            "history": [{"reason": "测试", "action": "set"}],
        },
    )

    _, detail = state.group_detail("g-multi")
    assert detail["version"] == 2
    assert detail["observing"]["active"] is True
    assert detail["self_tune"]["managed_fields"] == ["ambient.cooldown_s"]
    assert detail["effective_sections"]["reply"]["max_chars"] == 500
    assert len(detail["group_sections"]) >= 10

    status_reset, reset_body = state.reset_group_self_tune({"group": "g-multi"})
    assert status_reset == 200 and reset_body["cleared"] is True
    assert reset_body["section_overrides"] == {
        "ambient": {"observe_follow_style": True},
        "reply": {"max_chars": 500},
    }


def test_read_parsed_caches_yaml_until_file_changes(work_dir: Path, monkeypatch) -> None:
    path = _write(work_dir)
    state = _state(path)
    parse_calls = 0
    original_parse = console._parse_raw

    def counted_parse(text: str):
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(text)

    monkeypatch.setattr(console, "_parse_raw", counted_parse)

    first, _ = state._read_parsed()
    second, _ = state._read_parsed()
    assert first is second
    assert parse_calls == 1

    state.save({"ambient.cooldown_s": 333.0}, None, force=False)
    third, _ = state._read_parsed()
    assert parse_calls == 2
    assert third["ambient"]["cooldown_s"] == 333.0
