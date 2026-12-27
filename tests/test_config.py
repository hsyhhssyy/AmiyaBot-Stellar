"""配置层测试：缺失项与非法项都必须被「一次性汇总」拦下。

配置只有一个来源——``config.yaml``（含 ``secrets`` 段）。所有用例都显式传入临时
路径，并清空相关环境变量，因此不依赖本机是否真的有凭据文件（离线可跑）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from stellar.config import REQUIRED_FIELD_HINTS, ServerConfig, Settings, StickerConfig, load_settings, provider_profile
from stellar.core.errors import ConfigError, render_config_error

# 必填凭据的 YAML 路径（与 config.yaml 的 secrets 段一致）
REQUIRED_KEYS = tuple(REQUIRED_FIELD_HINTS)

# 一份合法的 secrets 段（必填的 QQ 凭据；模型账号在 llm 段）
_VALID_SECRETS = (
    "secrets:\n"
    "  qq_appid: '102000001'\n"
    "  qq_token: 'qq-token-for-test'\n"
    "  qq_client_secret: 'qq-secret-for-test'\n"
)


def _llm_block(extra: str = "") -> str:
    """合法的 llm 段；``extra`` 是追加的缩进行（不要再另起一个 ``llm:``）。"""
    return "llm:\n  api_key: 'sk-test'\n  model: 'gpt-4o-mini'\n" + extra


# 完整凭据（QQ + 模型），不含 mcp 段
_CREDENTIALS = _VALID_SECRETS + _llm_block()

_MINIMAL_MCP = "mcp:\n  servers:\n    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n"

_ENV_KEYS = ("QQ_APPID", "QQ_TOKEN", "QQ_CLIENT_SECRET", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL")


@pytest.fixture
def paths(monkeypatch: pytest.MonkeyPatch, work_dir: Path) -> dict[str, str]:
    """清空相关环境变量，并给出临时目录内的路径。"""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return {
        "config": str(work_dir / "absent.yaml"),
        "tmp": str(work_dir),
    }


def _write(path: str, text: str) -> str:
    Path(path).write_text(text, encoding="utf-8")
    return path


def _config_with(paths: dict[str, str], body: str, name: str = "config.yaml") -> str:
    """在临时目录写一份配置文件并返回路径。"""
    return _write(Path(paths["tmp"], name).as_posix(), body)


def _minimal_config(paths: dict[str, str]) -> str:
    """最小合法配置：合法凭据 + 一个可达（但不连）的 MCP 地址。"""
    return _config_with(paths, _CREDENTIALS + _MINIMAL_MCP, "minimal.yaml")


# ---------------------------------------------------------------------------
# 缺失项
# ---------------------------------------------------------------------------


def test_missing_secrets_are_reported_as_missing_items(paths: dict[str, str]) -> None:
    """只写了 MCP 地址时，4 个必填凭据全部进 ``missing``，且带 YAML 路径与中文说明。"""
    config_path = _config_with(paths, _MINIMAL_MCP)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    error = excinfo.value
    assert len(error.missing) == len(REQUIRED_FIELD_HINTS) == 4
    joined = "\n".join(error.missing)
    for key in REQUIRED_KEYS:
        assert key in joined, f"{key} 应出现在缺失项清单里"
        assert REQUIRED_FIELD_HINTS[key] in joined, "缺失项应带中文说明"
    assert error.invalid == [], "仅有缺失项时不应混入非法项"


def test_blank_value_counts_as_missing(paths: dict[str, str]) -> None:
    """``cp config.yaml.example config.yaml`` 后不填值（空字符串）应判为缺失，而不是非法。"""
    config_path = _config_with(
        paths,
        "secrets:\n  qq_appid: ''\n  qq_client_secret: 'secret'\n" + _llm_block() + _MINIMAL_MCP,
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any("secrets.qq_appid" in item for item in excinfo.value.missing)
    assert excinfo.value.invalid == []


def test_null_value_counts_as_missing(paths: dict[str, str]) -> None:
    """``qq_appid:``（YAML 的 null）也归为「没填」，不报类型错误。"""
    config_path = _config_with(
        paths,
        "secrets:\n  qq_appid:\n  qq_client_secret: 'secret'\n" + _llm_block() + _MINIMAL_MCP,
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any("secrets.qq_appid" in item for item in excinfo.value.missing)
    assert excinfo.value.invalid == []


def test_missing_llm_credentials_are_reported_as_missing(paths: dict[str, str]) -> None:
    """模型账号是必填：空值归进 missing（不是 invalid），路径指向它所属的 llm 段。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS + "llm:\n  api_key: ''\n  model: ''\n" + _MINIMAL_MCP,
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    error = excinfo.value
    assert error.invalid == []
    joined = "\n".join(error.missing)
    assert "llm.api_key" in joined
    assert "llm.model" in joined


# ---------------------------------------------------------------------------
# 非法项
# ---------------------------------------------------------------------------


def test_invalid_mcp_url_is_reported(paths: dict[str, str]) -> None:
    """缺少 ``http(s)://`` 前缀的 url 应进 ``invalid``，且定位到具体条目下标。"""
    config_path = _config_with(
        paths,
        _CREDENTIALS + "mcp:\n  servers:\n    - name: amiya\n      url: '192.168.1.10:9000/mcp'\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    error = excinfo.value
    assert error.missing == []
    assert any(item.startswith("mcp.servers[0].url") for item in error.invalid), error.invalid


def test_all_servers_disabled_is_invalid(paths: dict[str, str]) -> None:
    """全部 ``enabled=false`` 视为非法（否则启动后必然知识库不可用）。"""
    config_path = _config_with(
        paths,
        _CREDENTIALS + "mcp:\n  servers:\n"
        "    - name: amiya\n      url: 'http://127.0.0.1:9000/mcp'\n      enabled: false\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any("enabled=true" in item for item in excinfo.value.invalid), excinfo.value.invalid


def test_duplicate_server_name_is_invalid(paths: dict[str, str]) -> None:
    """服务端重名会让工具名前缀冲突，必须拦下。"""
    config_path = _config_with(
        paths,
        _CREDENTIALS + "mcp:\n  servers:\n"
        "    - name: amiya\n      url: 'http://127.0.0.1:9000/mcp'\n"
        "    - name: amiya\n      url: 'http://127.0.0.1:9001/mcp'\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any("重复" in item for item in excinfo.value.invalid), excinfo.value.invalid


@pytest.mark.parametrize(
    "yaml_text, expect_keyword",
    [
        (
            "reply:\n  max_chars: 100\nmcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n",
            "reply.max_chars",
        ),
        (
            "reply:\n  button_columns: 9\nmcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n",
            "reply.button_columns",
        ),
        (
            "reply:\n  button_max: 40\nmcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n",
            "reply.button_max",
        ),
        (
            "reply:\n  button_ttl_s: -1\nmcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n",
            "reply.button_ttl_s",
        ),
        (
            "agent:\n  max_tool_rounds: 0\nmcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp'}\n",
            "agent.max_tool_rounds",
        ),
        (
            "mcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp', timeout_ms: 100}\n",
            "timeout_ms",
        ),
        (
            "mcp:\n  servers:\n"
            "    - {name: amiya, url: 'http://127.0.0.1:9000/mcp', proxy: '127.0.0.1:7890'}\n",
            "mcp.servers[0].proxy",
        ),
    ],
)
def test_semantic_validation_errors(
    paths: dict[str, str],
    yaml_text: str,
    expect_keyword: str,
) -> None:
    """跨字段语义校验逐条命中。"""
    config_path = _config_with(paths, _CREDENTIALS + yaml_text)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any(expect_keyword in item for item in excinfo.value.invalid), excinfo.value.invalid


@pytest.mark.parametrize(
    "extra_llm, expect_keyword",
    [
        ("  thinking: maybe\n", "llm.thinking"),
        ("  reasoning_effort: extreme\n", "llm.reasoning_effort"),
        ("  extra_body:\n    model: hacked\n", "llm.extra_body"),
    ],
)
def test_llm_semantic_validation_errors(
    paths: dict[str, str],
    extra_llm: str,
    expect_keyword: str,
) -> None:
    """模型段的语义校验：字段追加在同一个 ``llm:`` 块里，不另起一段。"""
    config_path = _config_with(paths, _VALID_SECRETS + _llm_block(extra_llm) + _MINIMAL_MCP)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any(expect_keyword in item for item in excinfo.value.invalid), excinfo.value.invalid


def test_secrets_section_must_be_mapping(paths: dict[str, str]) -> None:
    """``secrets`` 写成标量时要给出可读的非法项，而不是静默当成「没填」。"""
    config_path = _config_with(paths, "secrets: oops\n" + _MINIMAL_MCP)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any(item.startswith("secrets：") for item in excinfo.value.invalid), excinfo.value.invalid


def test_broken_yaml_is_invalid_not_crash(paths: dict[str, str]) -> None:
    """YAML 语法错误应变成可读的非法项，而不是裸异常。"""
    config_path = _config_with(paths, "mcp: [unclosed\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any("config.yaml" in item for item in excinfo.value.invalid), excinfo.value.invalid


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_valid_settings_are_loaded(paths: dict[str, str]) -> None:
    """凭据齐全 + 只写 MCP 地址 → 其余行为参数取内置默认值。"""
    settings = load_settings(config_path=_minimal_config(paths))

    assert isinstance(settings, Settings)
    assert settings.secrets.qq_appid == "102000001"
    assert settings.secrets.qq_token == "qq-token-for-test"
    assert settings.behavior.llm.api_key == "sk-test"
    assert settings.behavior.llm.model == "gpt-4o-mini"
    assert settings.behavior.llm.base_url is None, "空的可选项应归一化为 None"

    assert settings.behavior.reply.max_chars == 1500
    assert settings.behavior.memory.max_turns == 10
    assert settings.behavior.agent.max_tool_rounds == 6

    enabled = settings.enabled_servers()
    assert len(enabled) == 1 and enabled[0].name == "amiya"
    assert enabled[0].url == "http://127.0.0.1:9000/mcp"
    assert enabled[0].use_env_proxy is False, "默认必须绕开环境代理（内网被劫持会 502）"
    assert settings.server_timeouts() == {"amiya": 15.0}


def test_yaml_overrides_defaults(paths: dict[str, str]) -> None:
    """config.yaml 的取值覆盖内置默认值。"""
    config_path = _config_with(
        paths,
        _CREDENTIALS
        + (
            "reply:\n"
            "  max_chars: 800\n"
            "memory:\n"
            "  max_turns: 3\n"
            "mcp:\n"
            "  servers:\n"
            "    - name: amiya\n"
            "      url: 'http://127.0.0.1:9000/mcp'\n"
            "      timeout_ms: 5000\n"
            "      use_env_proxy: true\n"
        ),
    )

    settings = load_settings(config_path=config_path)

    assert settings.behavior.reply.max_chars == 800
    assert settings.behavior.memory.max_turns == 3
    assert settings.behavior.mcp.servers[0].timeout_ms == 5000
    assert settings.behavior.mcp.servers[0].use_env_proxy is True
    assert settings.server_timeouts() == {"amiya": 5.0}


def test_environment_variables_are_ignored(
    monkeypatch: pytest.MonkeyPatch, paths: dict[str, str]
) -> None:
    """配置只认 config.yaml：环境变量里的同名凭据不再生效（.env 已移除）。"""
    monkeypatch.setenv("QQ_APPID", "102000001")
    monkeypatch.setenv("QQ_CLIENT_SECRET", "qq-secret-for-test")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=_config_with(paths, _MINIMAL_MCP))

    assert len(excinfo.value.missing) == 4, excinfo.value.missing


def test_provider_default_base_urls() -> None:
    """四个协议自带默认端点，llm.base_url 留空时由它兜底。"""
    assert provider_profile("openai").base_url == "https://api.openai.com/v1"
    assert provider_profile("anthropic").base_url == "https://api.anthropic.com/v1"
    assert provider_profile("responses").base_url == "https://api.openai.com/v1"
    assert provider_profile("gemini").base_url == "https://generativelanguage.googleapis.com/v1beta"


@pytest.mark.parametrize(
    ("legacy", "expected_protocol", "expected_base"),
    [
        ("deepseek", "openai", "https://api.deepseek.com/v1"),
        ("doubao", "openai", "https://ark.cn-beijing.volces.com/api/v3"),
        ("astraflow_gemini", "gemini", "https://api.modelverse.cn/v1beta"),
    ],
)
def test_legacy_providers_migrate_with_default_base_url(
    paths: dict[str, str], legacy: str, expected_protocol: str, expected_base: str
) -> None:
    """旧厂商名读取时自动折成目标协议，base_url 留空时补回原默认端点。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS
        + _llm_block(f"  provider: {legacy}\n  reasoning_effort: max\n  thinking: disabled\n")
        + _MINIMAL_MCP,
    )

    llm = load_settings(config_path=config_path).behavior.llm

    assert llm.provider == expected_protocol
    assert llm.base_url == expected_base
    assert llm.reasoning_effort == "max"
    assert llm.thinking == "disabled"


def test_legacy_provider_preserves_explicit_base_url(paths: dict[str, str]) -> None:
    """旧厂商名若显式填了 base_url，迁移后不得被默认地址覆盖。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS
        + _llm_block("  provider: deepseek\n  base_url: 'https://proxy.example.com/v1'\n")
        + _MINIMAL_MCP,
    )

    llm = load_settings(config_path=config_path).behavior.llm

    assert llm.provider == "openai"
    assert llm.base_url == "https://proxy.example.com/v1"


def test_unknown_provider_is_rejected(paths: dict[str, str]) -> None:
    """未知协议直接报错拦下，不静默回落。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS + _llm_block("  provider: unknown_proto\n") + _MINIMAL_MCP,
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any(item.startswith("llm.provider") for item in excinfo.value.invalid)


def test_llm_proxy_blank_means_direct(paths: dict[str, str]) -> None:
    """proxy 留空 = 直连，空串要归一成 None（而不是当成一个空地址）。"""
    config_path = _config_with(paths, _VALID_SECRETS + _llm_block("  proxy: ''\n") + _MINIMAL_MCP)

    assert load_settings(config_path=config_path).behavior.llm.proxy is None


def test_proxy_switch_on_uses_address(paths: dict[str, str]) -> None:
    """显式打开开关后地址才生效。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS + _llm_block("  proxy_enabled: true\n  proxy: 'http://127.0.0.1:7890'\n") + _MINIMAL_MCP,
    )

    assert load_settings(config_path=config_path).behavior.llm.effective_proxy == "http://127.0.0.1:7890"


def test_proxy_switch_defaults_to_off(paths: dict[str, str]) -> None:
    """不写开关 = 不走代理：填了地址也不会被默认值悄悄启用。"""
    config_path = _config_with(paths, _VALID_SECRETS + _llm_block("  proxy: 'http://127.0.0.1:7890'\n") + _MINIMAL_MCP)

    llm = load_settings(config_path=config_path).behavior.llm

    assert llm.proxy_enabled is False
    assert llm.effective_proxy is None


def test_proxy_switch_off_ignores_address(paths: dict[str, str]) -> None:
    """开关关掉时地址照旧保留、但不生效：换厂商只翻开关，不用删地址。"""
    config_path = _config_with(
        paths,
        _VALID_SECRETS + _llm_block("  proxy_enabled: false\n  proxy: 'http://127.0.0.1:7890'\n") + _MINIMAL_MCP,
    )

    llm = load_settings(config_path=config_path).behavior.llm

    assert llm.proxy == "http://127.0.0.1:7890"
    assert llm.effective_proxy is None


def test_llm_proxy_requires_scheme(paths: dict[str, str]) -> None:
    """漏写协议头的代理地址在启动期就拦下，别等到第一次调用才发现连不上。"""
    config_path = _config_with(paths, _VALID_SECRETS + _llm_block("  proxy: '127.0.0.1:7890'\n") + _MINIMAL_MCP)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    assert any(item.startswith("llm.proxy") for item in excinfo.value.invalid)


# ---------------------------------------------------------------------------
# 老配置兼容：升级不该让一份能跑的配置起不来
# ---------------------------------------------------------------------------


def test_legacy_secrets_are_hoisted(paths: dict[str, str]) -> None:
    """老结构（模型凭据写在 secrets 段）仍能读，并按新位置生效。"""
    config_path = _config_with(
        paths,
        "secrets:\n"
        "  qq_appid: '102000001'\n"
        "  qq_client_secret: 'qq-secret-for-test'\n"
        "  llm_api_key: 'sk-legacy'\n"
        "  llm_model: 'deepseek-flash'\n"
        "  llm_base_url: 'https://gw.example.com/v1'\n"
        "  mcp_auth_token: 'mcp-token'\n"
        "  web_api_key: 'sk-web'\n" + _MINIMAL_MCP,
    )

    behavior = load_settings(config_path=config_path).behavior
    assert behavior.llm.api_key == "sk-legacy"
    assert behavior.llm.model == "deepseek-flash"
    assert behavior.llm.base_url == "https://gw.example.com/v1"
    assert behavior.mcp.auth_token == "mcp-token"
    assert behavior.web.api_key == "sk-web"


def test_new_location_wins_over_legacy(paths: dict[str, str]) -> None:
    """两边都填时以新位置为准：老值只提示，不覆盖用户刚写的新值。"""
    config_path = _config_with(
        paths,
        "secrets:\n"
        "  qq_appid: '102000001'\n"
        "  qq_client_secret: 'qq-secret-for-test'\n"
        "  llm_model: 'stale-model'\n"
        "llm:\n"
        "  api_key: 'sk-new'\n"
        "  model: 'deepseek-flash'\n" + _MINIMAL_MCP,
    )

    assert load_settings(config_path=config_path).behavior.llm.model == "deepseek-flash"


def test_shipped_example_template_only_needs_filling() -> None:
    """仓库里的 config.yaml.example 必须能解析，且只差凭据与 MCP 地址。"""
    example = Path(__file__).resolve().parents[1] / "config.yaml.example"
    assert example.exists(), "空配置模板必须入库"

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=str(example))

    error = excinfo.value
    assert len(error.missing) == 4, error.missing
    assert any(item.startswith("mcp.servers[0].url") for item in error.invalid), error.invalid
    assert not any("secrets." in item and "必填" not in item for item in error.invalid), error.invalid

    text = example.read_text(encoding="utf-8")
    assert "llm_api_key" not in text, "模型凭据应该写在 llm 段，不要再塞回 secrets"


def test_stickers_template_has_every_default() -> None:
    example = Path(__file__).resolve().parents[1] / "config.yaml.example"
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))["stickers"]

    assert raw == StickerConfig().model_dump()


# ---------------------------------------------------------------------------
# 报错呈现
# ---------------------------------------------------------------------------


def test_config_error_renders_readable_report(paths: dict[str, str]) -> None:
    """``render_config_error`` 输出缺失项 / 非法项 / 修复提示三段（不抛裸栈）。"""
    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=paths["config"])

    rendered = render_config_error(excinfo.value)
    assert "配置校验失败" in rendered
    assert "缺失项（4）" in rendered
    assert "修复提示" in rendered
    assert "secrets.qq_appid" in rendered
    assert "cp config.yaml.example config.yaml" in rendered


def test_config_error_str_mentions_counts(paths: dict[str, str]) -> None:
    """``ConfigError.__str__`` 汇总数量与明细，便于 CLI 一行打印。"""
    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=paths["config"])

    message = str(excinfo.value)
    assert "缺失 4 项" in message
    assert "secrets.qq_client_secret" in message


def test_config_error_is_explained_by_its_own_renderer() -> None:
    """配置错误只在启动期由 ``render_config_error`` 说明，不进聊天。"""
    message = render_config_error(ConfigError(["llm.api_key"], []))
    assert "llm.api_key" in message


def test_qq_token_is_optional(paths: dict[str, str]) -> None:
    """群机器人 v2 只用 appid + app_secret；``qq_token`` 留空不应报缺失。"""
    config_path = _config_with(
        paths,
        "secrets:\n  qq_appid: '102000001'\n  qq_client_secret: 'secret'\n"
        "llm:\n  api_key: 'sk-x'\n  model: 'deepseek-flash'\n" + _MINIMAL_MCP,
    )

    settings = load_settings(config_path=config_path)

    assert settings.secrets.qq_token == ""
    assert settings.secrets.qq_appid == "102000001"


# ---------------------------------------------------------------------------
# MCP 地址必填（无内置默认值）
# ---------------------------------------------------------------------------


def test_server_config_has_no_default_url() -> None:
    """不允许出现内置地址：留空就是留空，交给校验拦。"""
    assert ServerConfig().url == ""


def test_missing_config_file_blocks_startup(paths: dict[str, str]) -> None:
    """没有 config.yaml（= 没有地址、也没有凭据）→ 直接拦住启动。"""
    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=paths["config"])

    joined = "\n".join(excinfo.value.invalid)
    assert "mcp.servers[0].url" in joined
    assert "必填" in joined
    assert len(excinfo.value.missing) == 4


def test_blank_url_in_yaml_is_invalid(paths: dict[str, str]) -> None:
    """config.yaml 里写了 key 但值为空，同样算必填缺失（不是「格式错误」）。"""
    config_path = _config_with(
        paths,
        _CREDENTIALS + "mcp:\n  servers:\n    - {name: amiya, url: ''}\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    joined = "\n".join(excinfo.value.invalid)
    assert "必填" in joined
    assert "http(s)://" not in joined, "空值应该是「必填」，不该报成「格式不对」"

    # 只有非法项时，修复提示不该让人去 cp 模板
    rendered = render_config_error(excinfo.value)
    assert "config.yaml" in rendered
    assert "cp config.yaml.example config.yaml" not in rendered


def test_web_enabled_requires_own_api_key(paths: dict[str, str]) -> None:
    """web.enabled=true 却没有 web.api_key：直接拦下，不回落 llm.api_key。

    搜索是 DeepSeek 专属接口，与「主模型是哪家」无关；回落只会把 401 推迟到运行时。
    """
    config_path = _config_with(paths, _CREDENTIALS + _MINIMAL_MCP + "web:\n  enabled: true\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    joined = "\n".join(excinfo.value.invalid)
    assert "web.api_key" in joined
    assert "必填" in joined or "单独填" in joined


def test_tts_enabled_requires_own_api_key(paths: dict[str, str]) -> None:
    """tts.enabled=true 却没有 tts.api_key：同样拦下，不再借用模型 key。"""
    config_path = _config_with(paths, _CREDENTIALS + _MINIMAL_MCP + "tts:\n  enabled: true\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)

    joined = "\n".join(excinfo.value.invalid)
    assert "tts.api_key" in joined


def test_web_and_tts_accept_own_keys(paths: dict[str, str]) -> None:
    """各自填了 key 就通过，且读取到的是各自的 key（不是 llm.api_key）。"""
    body = (
        _CREDENTIALS
        + _MINIMAL_MCP
        + "web:\n  enabled: true\n  api_key: 'sk-web-own'\n"
        + "tts:\n  enabled: true\n  api_key: 'sk-tts-own'\n"
    )
    settings = load_settings(config_path=_config_with(paths, body))

    assert settings.behavior.web.api_key == "sk-web-own"
    assert settings.behavior.tts.api_key == "sk-tts-own"
    assert settings.behavior.llm.api_key == "sk-test"


def test_web_and_tts_disabled_need_no_key(paths: dict[str, str]) -> None:
    """关着的时候不要求 key——否则模板都过不了校验。"""
    body = _CREDENTIALS + _MINIMAL_MCP + "web:\n  enabled: false\n  api_key: ''\ntts:\n  enabled: false\n"
    settings = load_settings(config_path=_config_with(paths, body))

    assert settings.behavior.web.api_key is None
    assert settings.behavior.tts.api_key is None


def test_tts_modelverse_requires_key_and_voice(paths: dict[str, str]) -> None:
    """modelverse 走云端接口：key 与音色 ID 都是必填，缺一个就启动不起来。"""
    body = (
        _CREDENTIALS
        + _MINIMAL_MCP
        + "tts:\n  enabled: true\n  provider: modelverse\n  api_key: 'sk-mv'\n  voice_id: ''\n"
    )
    config_path = _config_with(paths, body)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=config_path)
    assert "tts.voice_id" in "\n".join(excinfo.value.invalid)

    no_key = _config_with(paths, _CREDENTIALS + _MINIMAL_MCP + "tts:\n  enabled: true\n  provider: modelverse\n")
    with pytest.raises(ConfigError) as key_excinfo:
        load_settings(config_path=no_key)
    assert "tts.api_key" in "\n".join(key_excinfo.value.invalid)


def test_tts_modelverse_default_base_url(paths: dict[str, str]) -> None:
    """留空 base_url 时取 ModelVerse 中国大陆节点，不是 DeepSeek 的。"""
    body = (
        _CREDENTIALS
        + _MINIMAL_MCP
        + "tts:\n  enabled: true\n  provider: modelverse\n  api_key: 'sk-mv'\n  voice_id: 'v-1'\n"
    )
    settings = load_settings(config_path=_config_with(paths, body))

    assert settings.behavior.tts.effective_base_url == "https://api.modelverse.cn"


def test_tts_amiya_requires_base_url(paths: dict[str, str]) -> None:
    """amiya 是部署方自建的服务，没有内置默认地址：开着时 base_url 必填。"""
    head = (
        _CREDENTIALS
        + _MINIMAL_MCP
        + "tts:\n  enabled: true\n  provider: amiya\n  ref_audio_path: 'a.wav'\n  prompt_text: 'x'\n"
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(config_path=_config_with(paths, head))

    assert "tts.base_url" in "\n".join(excinfo.value.invalid)

    filled = _config_with(paths, head + "  base_url: 'http://127.0.0.1:9880'\n")
    assert load_settings(config_path=filled).behavior.tts.effective_base_url == "http://127.0.0.1:9880"


def test_plugin_allowlist_is_opt_in_and_only_from_yaml(paths) -> None:
    assert not load_settings(_minimal_config(paths)).plugins.enabled
    text = """
plugins:
  enabled: true
  items:
    counter: {}
    sample:
      enabled: true
      accounts: ["main"]
      groups: ["111"]
      options: {service: "amiya"}
"""
    plugins = load_settings(_config_with(paths, _CREDENTIALS + _MINIMAL_MCP + text)).plugins
    assert plugins.enabled and not plugins.items["counter"].enabled
    assert plugins.items["sample"].groups == ["111"]
    assert plugins.items["sample"].options == {"service": "amiya"}


@pytest.mark.parametrize("line", ["items: {'../bad': {}}", "timeout_s: 0", "items: {sample: {group: []}}"])
def test_invalid_plugin_config_is_rejected(paths, line) -> None:
    with pytest.raises(ConfigError) as caught:
        load_settings(_config_with(paths, _CREDENTIALS + _MINIMAL_MCP + "plugins:\n  " + line))
    assert any(path.startswith("plugins.") for path in caught.value.invalid)
