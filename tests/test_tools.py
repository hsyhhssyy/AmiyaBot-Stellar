"""工具注册表测试：命名、前缀、去重、schema 转换与回填映射。

另含 补充的 schema / 容错用例。
"""

from __future__ import annotations

import hashlib

import pytest

from stellar.agent.tools import MAX_TOOL_NAME, ToolRegistry, slug_server
from tests.conftest import FakeToolSession, make_tool


def _names(registry: ToolRegistry) -> list[str]:
    return [spec.name for spec in registry.llm_tools()]


# ---------------------------------------------------------------------------
# 命名规则
# ---------------------------------------------------------------------------


async def test_single_server_keeps_original_name() -> None:
    """单服务端：一律不加前缀。"""
    session = FakeToolSession("amiya", [make_tool("amiya", "search")])

    registry = await ToolRegistry.build([session], {"amiya": 15.0})

    assert _names(registry) == ["search"]
    resolved = registry.resolve("search")
    assert resolved is not None
    assert (resolved.server, resolved.original_name) == ("amiya", "search")
    assert resolved.session is session
    assert resolved.timeout_s == 15.0


async def test_conflicting_names_get_server_prefix() -> None:
    """两服务端同名工具 → ``{server}__{name}``，且回填映射正确。"""
    left = FakeToolSession("amiya", [make_tool("amiya", "search")])
    right = FakeToolSession("other", [make_tool("other", "search")])

    registry = await ToolRegistry.build([left, right], {"amiya": 12.0, "other": 7.0})

    assert _names(registry) == ["amiya__search", "other__search"]

    resolved_left = registry.resolve("amiya__search")
    resolved_right = registry.resolve("other__search")
    assert resolved_left is not None and resolved_right is not None
    assert (resolved_left.server, resolved_left.original_name) == ("amiya", "search")
    assert (resolved_right.server, resolved_right.original_name) == ("other", "search")
    assert resolved_left.session is left
    assert resolved_right.session is right
    assert resolved_left.timeout_s == 12.0
    assert resolved_right.timeout_s == 7.0


async def test_unique_name_across_servers_keeps_original_name() -> None:
    """多服务端但工具名唯一 → 保留原名（不加多余前缀）。"""
    left = FakeToolSession("amiya", [make_tool("amiya", "get_material")])
    right = FakeToolSession("other", [make_tool("other", "search")])

    registry = await ToolRegistry.build([left, right], {})

    assert _names(registry) == ["get_material", "search"]
    assert registry.resolve("get_material").server == "amiya"  # type: ignore[union-attr]
    assert registry.resolve("search").server == "other"  # type: ignore[union-attr]


async def test_server_name_is_slugified_in_prefix() -> None:
    """服务端名里的空格/连字符要变下划线，保证符合函数名规则。"""
    assert slug_server("ami-ya 1") == "ami_ya_1"

    left = FakeToolSession("ami-ya 1", [make_tool("ami-ya 1", "search")])
    right = FakeToolSession("other", [make_tool("other", "search")])

    registry = await ToolRegistry.build([left, right], {})

    assert "ami_ya_1__search" in _names(registry)
    assert registry.resolve("ami_ya_1__search").server == "ami-ya 1"  # type: ignore[union-attr]


async def test_long_server_name_is_capped_by_slug() -> None:
    """超长服务端名：slug 上限 32 字符，最终名仍在 64 字符内且可回填。"""
    long_server = "s" * 60
    left = FakeToolSession(long_server, [make_tool(long_server, "search")])
    right = FakeToolSession("other", [make_tool("other", "search")])

    registry = await ToolRegistry.build([left, right], {})

    names = _names(registry)
    assert all(len(name) <= MAX_TOOL_NAME for name in names), names
    long_name = next(name for name in names if name.endswith("__search") and name.startswith("s"))
    assert long_name == f"{'s' * 32}__search"
    assert registry.resolve(long_name).server == long_server  # type: ignore[union-attr]


async def test_overlong_tool_name_is_truncated_with_hash() -> None:
    """超长工具名 → 前 46 字符 + ``__`` + 8 位 sha1，总长 ≤ 64。"""
    long_tool_name = "t" * 70
    session = FakeToolSession("amiya", [make_tool("amiya", long_tool_name)])

    registry = await ToolRegistry.build([session], {})

    (name,) = _names(registry)
    expected = f"{long_tool_name[:46]}__{hashlib.sha1(long_tool_name.encode('utf-8')).hexdigest()[:8]}"
    assert name == expected
    assert len(name) <= MAX_TOOL_NAME
    assert registry.resolve(name).original_name == long_tool_name  # type: ignore[union-attr]


async def test_deterministic_dedup_when_generated_prefix_collides() -> None:
    """原始名本身含 ``__``，与新生成的前缀撞车 → 后者确定性变成 ``_2``。"""
    left = FakeToolSession("a", [make_tool("a", "search")])
    right = FakeToolSession(
        "b",
        [make_tool("b", "search"), make_tool("b", "a__search")],
    )

    registry = await ToolRegistry.build([left, right], {})

    names = _names(registry)
    assert len(names) == len(set(names)), f"工具名必须唯一：{names}"
    assert all(len(name) <= MAX_TOOL_NAME for name in names)

    # ``a`` 的 search 因同名冲突被加前缀 → a__search（先占位）
    assert registry.resolve("a__search").original_name == "search"  # type: ignore[union-attr]
    assert registry.resolve("a__search").server == "a"  # type: ignore[union-attr]
    # ``b`` 的原始名 a__search 撞车 → a__search_2
    assert registry.resolve("a__search_2").original_name == "a__search"  # type: ignore[union-attr]
    assert registry.resolve("a__search_2").server == "b"  # type: ignore[union-attr]
    assert registry.resolve("b__search").original_name == "search"  # type: ignore[union-attr]


async def test_non_ascii_server_names_with_identical_slug_are_deduplicated() -> None:
    """两个中文服务端名 slug 后完全相同 → 仍靠确定性去重区分，绝不互相覆盖。

    这条守的是「前缀折叠/截断」类改动：只要 slug 撞车，``_unique_name`` 必须补 ``_2``，
    且回填仍指向各自服务端的原始工具名。
    """
    assert slug_server("中文服") == slug_server("日本語") == "___"

    left = FakeToolSession("中文服", [make_tool("中文服", "search")])
    right = FakeToolSession("日本語", [make_tool("日本語", "search")])

    registry = await ToolRegistry.build([left, right], {})

    names = _names(registry)
    assert len(names) == 2, f"两个服务端应产出 2 个工具名：{names}"
    assert len(set(names)) == 2, f"slug 撞车后必须去重：{names}"

    mapped = {registry.resolve(name).server: registry.resolve(name).original_name for name in names}  # type: ignore[union-attr]
    assert mapped == {"中文服": "search", "日本語": "search"}, mapped


async def test_unknown_tool_resolves_to_none() -> None:
    """模型幻觉出来的工具名 → ``resolve`` 返回 None（Agent 侧回填占位文本）。"""
    session = FakeToolSession("amiya", [make_tool("amiya", "search")])

    registry = await ToolRegistry.build([session], {})

    assert registry.resolve("hallucinated_tool") is None


# ---------------------------------------------------------------------------
# schema 转换
# ---------------------------------------------------------------------------


async def test_object_schema_is_passed_through() -> None:
    """``type == object`` 的 schema 原样透传（只补 properties）。"""
    schema = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    session = FakeToolSession("amiya", [make_tool("amiya", "search", "查实体", schema)])

    registry = await ToolRegistry.build([session], {})
    (spec,) = registry.llm_tools()

    assert spec.parameters == schema
    assert spec.description == "查实体"


async def test_non_object_schema_is_wrapped_into_payload() -> None:
    """非 object 的 schema 包进 ``payload``，并在描述里说明。"""
    session = FakeToolSession("amiya", [make_tool("amiya", "weird", "怪工具", {"type": "string"})])

    registry = await ToolRegistry.build([session], {})
    (spec,) = registry.llm_tools()

    assert spec.parameters["type"] == "object"
    assert spec.parameters["properties"]["payload"] == {"type": "string"}
    assert spec.parameters["required"] == ["payload"]
    assert "payload" in spec.description


async def test_missing_schema_falls_back_to_empty_object() -> None:
    """服务端没给 schema → 补最小合法 object schema。"""
    tool = make_tool("amiya", "search", "x", schema={})
    session = FakeToolSession("amiya", [tool])

    registry = await ToolRegistry.build([session], {})
    (spec,) = registry.llm_tools()

    assert spec.parameters == {"type": "object", "properties": {}}


async def test_multi_server_description_carries_server_tag() -> None:
    """多服务端时描述前加 ``[server] ``，便于模型区分来源。"""
    left = FakeToolSession("amiya", [make_tool("amiya", "search", "查实体")])
    right = FakeToolSession("other", [make_tool("other", "search", "查实体")])

    registry = await ToolRegistry.build([left, right], {})
    descriptions = {spec.name: spec.description for spec in registry.llm_tools()}

    assert descriptions["amiya__search"].startswith("[amiya] ")
    assert descriptions["other__search"].startswith("[other] ")


# ---------------------------------------------------------------------------
# 容错与默认值
# ---------------------------------------------------------------------------


async def test_no_sessions_yields_empty_registry() -> None:
    """没有任何会话（知识库不可用）→ 空注册表，不抛异常。"""
    registry = await ToolRegistry.build([], {})

    assert registry.is_empty() is True
    assert registry.llm_tools() == []
    assert registry.describe() == {}
    assert len(registry) == 0


async def test_list_tools_failure_skips_only_that_server() -> None:
    """单个服务端 ``list_tools`` 失败只跳过它，不影响其它服务端。"""
    broken = FakeToolSession("broken", list_tools_error=RuntimeError("boom"))
    healthy = FakeToolSession("amiya", [make_tool("amiya", "search")])

    registry = await ToolRegistry.build([broken, healthy], {})

    assert _names(registry) == ["search"]
    assert registry.resolve("search").server == "amiya"  # type: ignore[union-attr]


async def test_default_timeout_when_server_not_configured() -> None:
    """未配置超时的服务端使用内置默认值（15s）。"""
    session = FakeToolSession("amiya", [make_tool("amiya", "search")])

    registry = await ToolRegistry.build([session], {})

    assert registry.resolve("search").timeout_s == 15.0  # type: ignore[union-attr]


async def test_llm_tools_sorted_by_name() -> None:
    """``llm_tools()`` 按名字升序，保证请求体稳定可复现。"""
    session = FakeToolSession(
        "amiya",
        [make_tool("amiya", name) for name in ("search", "get_material", "get_stage_data")],
    )

    registry = await ToolRegistry.build([session], {})

    assert _names(registry) == ["get_material", "get_stage_data", "search"]


async def test_describe_maps_llm_name_to_original() -> None:
    """``describe()`` 用于排障：``llm_name -> (server, original)``。"""
    left = FakeToolSession("amiya", [make_tool("amiya", "search")])
    right = FakeToolSession("other", [make_tool("other", "search")])

    registry = await ToolRegistry.build([left, right], {})

    assert registry.describe() == {
        "amiya__search": ("amiya", "search"),
        "other__search": ("other", "search"),
    }


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("amiya", "amiya"),
        ("ami-ya", "ami_ya"),
        ("ami ya", "ami_ya"),
        ("ami.ya/1", "ami_ya_1"),
        ("", "srv"),
        ("中文服务端", "_____"),  # 每个非 ASCII 字符都换成下划线
    ],
)
def test_slug_server_normalization(raw: str, expected: str) -> None:
    """``slug_server`` 把任意服务端名整形为可用前缀。"""
    assert slug_server(raw) == expected


async def test_registry_build_lists_tools_concurrently() -> None:
    """多个工具会话的 list_tools 并发执行，总耗时接近慢的那个而不是串联累加。"""
    import asyncio
    import time

    started: list[str] = []

    class _SlowSession:
        def __init__(self, server: str) -> None:
            self.server = server

        async def list_tools(self):
            started.append(self.server)
            await asyncio.sleep(0.08)
            return [make_tool(self.server, f"tool_{self.server}")]

    t0 = time.monotonic()
    registry = await ToolRegistry.build([_SlowSession("s1"), _SlowSession("s2"), _SlowSession("s3")], {})
    elapsed = time.monotonic() - t0

    assert set(started) == {"s1", "s2", "s3"}
    assert len(registry.llm_tools()) == 3
    assert elapsed < 0.22
