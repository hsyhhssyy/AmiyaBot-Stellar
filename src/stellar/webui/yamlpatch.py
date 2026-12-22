"""保留注释的 YAML 写入：只替换值所在的那几个字符，其余行逐字节不变。

为什么不 ``yaml.safe_dump`` 整棵树：``config.yaml`` 的注释写的是「这个值为什么是它」，
比字段本身更值钱（每个默认值后面都跟着一条踩坑记录）。dump 会把它们全部抹掉，
所以配置控制台走文本级定点替换：改值、保留行尾注释、保留段落分隔线、保留缩进风格。

代价是只认这个仓库的书写惯例（顶层段 0 缩进、字段 2 空格、``mcp.servers`` 项 4 空格）。
定位失败时 **不写** 而不是猜——写坏一份含凭据的配置文件比少改一项贵得多。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from stellar.core.logging import get_logger

_log = get_logger(stage="webui")

# 顶层段名（``secrets:`` / ``ambient:`` …）
_SECTION_RE = re.compile(r"^([A-Za-z_][\w-]*):[ \t]*(?:#.*)?$")
# 形如 ``foo`` / ``foo.bar`` / ``foo-bar`` 的裸标量
_PLAIN_RE = re.compile(r"^[A-Za-z0-9_./:@+\u4e00-\u9fff][A-Za-z0-9_./:@+\u4e00-\u9fff+-]*$")
_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
# YAML 1.1 里会被解析成布尔的裸词：这些字符串必须加引号，否则存进去就变了类型
_KEYWORDS = frozenset({"true", "false", "yes", "no", "on", "off", "null", "none", "~", "y", "n", "nan", "inf"})

# ``mcp.servers[]`` 里各字段的书写顺序（新增服务端时按这个模板生成）
SERVER_FIELD_ORDER = (
    "name",
    "url",
    "transport",
    "enabled",
    "timeout_ms",
    "max_retry",
    "tools_cache_ttl_s",
    "use_env_proxy",
    "proxy",
)


class PatchError(Exception):
    """配置文本里找不到目标位置。

    调用方（控制台保存流程）把它当成「这一项没写成」，在响应里如实报告，
    不静默吞掉——用户以为存了、实际没存，比保存失败更难查。
    """


@dataclass(frozen=True)
class PatchResult:
    """单项写入结果。"""

    path: str
    changed: bool


def quote_string(value: str) -> str:
    """把字符串编码成 YAML 双引号标量（JSON 转义是 YAML 双引号的合法子集）。"""
    return json.dumps(value, ensure_ascii=False)


def encode_scalar(value: Any) -> str:
    """把 Python 标量编码成 YAML 文本（不带前导空格）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # repr 保证 0.1 这类值不会写成 0.10000000000000001；整数值保留 ``.0``，
        # 免得下次解析成 int（pydantic 能接受，但文件里 600 和 600.0 的语义不同）
        if value != value or value in (float("inf"), float("-inf")):  # NaN 自检
            raise PatchError(f"不支持写入非有限浮点数：{value!r}")
        return repr(value)
    if value is None:
        return "null"
    return encode_string(str(value))


def encode_string(text: str) -> str:
    """按需加引号：能裸写就裸写，否则双引号转义。"""
    if text == "":
        return '""'
    lowered = text.lower()
    if lowered in _KEYWORDS or _NUMERIC_RE.match(text):
        return quote_string(text)
    if _PLAIN_RE.match(text) and "#" not in text:
        return text
    return quote_string(text)


def encode_flow_list(values: list[Any]) -> str:
    """``["a", "b"]``：Flow 序列（单行，与模板里的 names / quiet_hours 一致）。"""
    items: list[str] = []
    for value in values:
        if isinstance(value, dict):
            items.append(encode_flow_map(value))
        elif isinstance(value, str):
            items.append(quote_string(value))
        else:
            items.append(encode_scalar(value))
    return "[" + ", ".join(items) + "]"


def encode_flow_map(value: dict[str, Any]) -> str:
    """``{"enable_thinking": true}``：Flow 映射，JSON 是 YAML 的子集。"""
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


class _SectionDumper(yaml.SafeDumper):
    """列表项缩进两格再写 ``-``（与仓库里的 ``servers`` 段一致，不贴着父键）。"""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def render_section(section: str, data: dict[str, Any], header: str = "") -> str:
    """把一整个顶层段渲染成 YAML 文本（用于 ``profiles`` 这种结构化段）。

    只用于**整段重写**：段内注释会随旧内容一起被替换，段外一个字节都不动。
    """
    dumped = yaml.dump(
        {section: data},
        Dumper=_SectionDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=100,
    )
    text = dumped.rstrip("\n")
    return f"{header.rstrip()}\n{text}" if header.strip() else text


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _split_trailing_comment(rest: str) -> tuple[str, str]:
    """把 ``key:`` 之后的部分拆成「值」与「行尾注释」。

    YAML 的行尾注释要求 ``#`` 前面有空白，所以只认 ``" #"``。
    """
    index = rest.find(" #")
    if index < 0:
        return rest, ""
    return rest[:index], rest[index:]


class ConfigDocument:
    """一份 ``config.yaml`` 的可编辑视图（保留原始排版与注释）。"""

    def __init__(self, text: str) -> None:
        # 用 "\n" 切分而不是 splitlines：后者会吃掉各种行尾差异，join 回去就变了
        self._lines: list[str] = text.split("\n")
        self._original = list(self._lines)

    @property
    def text(self) -> str:
        return "\n".join(self._lines)

    @property
    def changed(self) -> bool:
        return self._lines != self._original

    # ------------------------------------------------------------------
    # 定位
    # ------------------------------------------------------------------

    def _section_range(self, section: str) -> tuple[int, int]:
        """返回顶层段的 ``[start, end)``（start 指向 ``section:`` 那一行）。"""
        pattern = re.compile(rf"^{re.escape(section)}:[ \t]*(?:\{{[ \t]*\}}[ \t]*)?(?:#.*)?$")
        start = next((i for i, line in enumerate(self._lines) if pattern.match(line)), None)
        if start is None:
            raise PatchError(f"配置里没有 {section}: 段")
        end = len(self._lines)
        for index in range(start + 1, len(self._lines)):
            line = self._lines[index]
            if _is_blank_or_comment(line):
                continue
            if not line.startswith((" ", "\t")):
                end = index
                break
        return start, end

    def _field_range(self, section: str, key: str, indent: int = 2) -> tuple[int, int] | None:
        """返回 ``section.key`` 的 ``[key 行, 值块结束)``。"""
        start, end = self._section_range(section)
        prefix = " " * indent
        pattern = re.compile(rf"^{prefix}{re.escape(key)}:(.*)$")
        for index in range(start + 1, end):
            match = pattern.match(self._lines[index])
            if not match:
                continue
            block_end = index + 1
            while block_end < end:
                line = self._lines[block_end]
                if not line.strip():
                    break
                if _indent_of(line) <= indent:
                    break
                block_end += 1
            return index, block_end
        return None

    def _last_content_line(self, start: int, end: int) -> int:
        """段内最后一个非空、非注释行的下标（插入新字段用）。"""
        for index in range(end - 1, start, -1):
            line = self._lines[index]
            if not _is_blank_or_comment(line):
                return index
        return start

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def set_value(self, section: str, key: str, value: Any) -> PatchResult:
        """写入 ``section.key``；字段不存在时在段末补一行。"""
        field = self._field_range(section, key)
        if field is None:
            self._insert_field(section, key, value)
            return PatchResult(f"{section}.{key}", True)

        index, block_end = field
        line = self._lines[index]
        _, comment = _split_trailing_comment(line.split(":", 1)[1])

        if isinstance(value, list):
            changed = self._write_list(index, block_end, key, value)
        elif isinstance(value, dict):
            # 普通字段只替换本行：下面的缩进注释可能是给人看的说明，不能一起删
            self._lines[index] = f"  {key}: {encode_flow_map(value)}{comment}"
            changed = True
        else:
            self._lines[index] = f"  {key}: {encode_scalar(value)}{comment}"
            changed = True

        if not changed:
            return PatchResult(f"{section}.{key}", False)
        return PatchResult(f"{section}.{key}", True)

    def _write_list(self, index: int, block_end: int, key: str, values: list[Any]) -> bool:
        """列表写入：原本是 block 就保持 block，原本是 flow 就保持 flow。"""
        following = self._lines[index + 1 : block_end]
        is_block = bool(following) and following[0].lstrip(" ").startswith("- ")
        head_comment = _split_trailing_comment(self._lines[index].split(":", 1)[1])[1]

        if not values:
            self._lines[index:block_end] = [f"  {key}: []{head_comment}"]
            return True

        if not is_block:
            self._lines[index] = f"  {key}: {encode_flow_list(values)}{head_comment}"
            return True

        indent = max(2, min(_indent_of(line) for line in following if line.strip()))
        block = [
            f"{' ' * indent}- "
            + (encode_flow_map(item) if isinstance(item, dict) else encode_string(str(item)))
            for item in values
        ]
        self._lines[index:block_end] = [f"  {key}:{head_comment}", *block]
        return True

    def _insert_field(self, section: str, key: str, value: Any) -> None:
        """在段末补一行（用户文件里删掉过的字段，从界面改回非默认值时会走到这里）。"""
        start, end = self._section_range(section)
        anchor = self._last_content_line(start, end)
        head, rest = self._lines[start].split(":", 1)
        current, comment = _split_trailing_comment(rest)
        if current.strip().startswith("{"):
            self._lines[start] = f"{head}:{comment}"
        if isinstance(value, list):
            rendered = encode_flow_list(value)
        elif isinstance(value, dict):
            rendered = encode_flow_map(value)
        else:
            rendered = encode_scalar(value)
        self._lines.insert(anchor + 1, f"  {key}: {rendered}")

    def replace_section(self, section: str, block: str, header: str = "") -> PatchResult:
        """整段替换 ``section:`` 的内容；段不存在时连同 ``header`` 追加到文件末尾。

        段尾紧邻的空行与注释（多半是下一段的说明）会保留，只换真正属于本段的
        内容行——否则每次保存模型配置都会把下一段的段落标题吃掉。段**上方**的注释
        同样保留：它可能是用户手写的说明，也可能是上一次生成的段落标题。
        """
        lines = block.rstrip("\n").split("\n")
        try:
            start, end = self._section_range(section)
        except PatchError:
            if self._lines and self._lines[-1].strip():
                self._lines.append("")
            if header.strip():
                self._lines.extend(header.rstrip("\n").split("\n"))
            self._lines.extend(lines)
            return PatchResult(f"{section}[+]", True)

        tail = end
        while tail > start + 1 and _is_blank_or_comment(self._lines[tail - 1]):
            tail -= 1
        if self._lines[start:tail] == lines:
            return PatchResult(section, False)
        self._lines[start:tail] = lines
        return PatchResult(section, True)

    # ------------------------------------------------------------------
    # mcp.servers 专用（列表项，缩进 4 / 6）
    # ------------------------------------------------------------------

    def set_initial_servers(self, servers: list[dict[str, Any]]) -> None:
        """写入尚无列表项的 ``mcp.servers``，保留列表标题上的注释。"""
        field = self._field_range("mcp", "servers")
        if field is None:
            self._insert_field("mcp", "servers", [])
            start, _ = self._servers_range()
        else:
            start, _ = field
        _, comment = _split_trailing_comment(self._lines[start].split(":", 1)[1])
        _, header, *items = render_section("mcp", {"servers": servers}).splitlines()
        self._lines[start : start + 1] = [f"{header}{comment}", *items]

    def _servers_range(self) -> tuple[int, int]:
        """返回 ``servers:`` 之下整个列表块的 ``[首项行, 块结束+1)``。"""
        start, end = self._section_range("mcp")
        header = next(
            (i for i in range(start + 1, end) if self._lines[i].startswith("  servers:")),
            None,
        )
        if header is None:
            raise PatchError("配置里没有 mcp.servers 段")
        item_start = next(
            (i for i in range(header + 1, end) if self._lines[i].startswith("    - ")),
            None,
        )
        if item_start is None:
            return header, header + 1
        # 列表块在「缩进回到 4 或更少、且不是新列表项」的第一行结束
        for index in range(item_start + 1, end):
            line = self._lines[index]
            if _is_blank_or_comment(line):
                continue
            if _indent_of(line) <= 4 and not line.startswith("    - "):
                return item_start, index
        return item_start, end

    def server_count(self) -> int:
        """列表项数量（没有 ``servers:`` 段时为 0）。"""
        try:
            start, end = self._servers_range()
        except PatchError:
            return 0
        return sum(1 for line in self._lines[start:end] if line.startswith("    - "))

    def _server_items(self) -> list[tuple[int, int]]:
        """返回每个服务端的 ``[起始行, 结束行)``。"""
        start, end = self._servers_range()
        starts = [i for i in range(start, end) if self._lines[i].startswith("    - ")]
        if not starts:
            return []
        starts.append(end)
        return [(starts[i], starts[i + 1]) for i in range(len(starts) - 1)]

    def set_server_value(self, index: int, key: str, value: Any) -> PatchResult:
        """写入第 ``index`` 个服务端的某个字段。"""
        items = self._server_items()
        if not 0 <= index < len(items):
            raise PatchError(f"mcp.servers[{index}] 不存在")
        start, end = items[index]

        # 首字段可能和 "- " 写在同一行（模板里就是 ``- name: amiya``）
        head = re.compile(rf"^(    - {re.escape(key)}:)(.*)$")
        match = head.match(self._lines[start])
        if match:
            _, comment = _split_trailing_comment(match.group(2))
            self._lines[start] = f"{match.group(1)} {encode_scalar(value)}{comment}"
            return PatchResult(f"mcp.servers[{index}].{key}", True)

        pattern = re.compile(rf"^      {re.escape(key)}:(.*)$")
        for line_no in range(start + 1, end):
            found = pattern.match(self._lines[line_no])
            if not found:
                continue
            _, comment = _split_trailing_comment(found.group(1))
            self._lines[line_no] = f"      {key}: {encode_scalar(value)}{comment}"
            return PatchResult(f"mcp.servers[{index}].{key}", True)

        anchor = end - 1
        while anchor > start and _is_blank_or_comment(self._lines[anchor]):
            anchor -= 1
        self._lines.insert(anchor + 1, f"      {key}: {encode_scalar(value)}")
        return PatchResult(f"mcp.servers[{index}].{key}", True)

    def add_server(self, item: dict[str, Any]) -> PatchResult:
        """追加一个服务端（按 :data:`SERVER_FIELD_ORDER` 生成字段顺序）。"""
        start, end = self._servers_range()
        block: list[str] = []
        for key in SERVER_FIELD_ORDER:
            if key not in item:
                continue
            prefix = "    - " if key == "name" else "      "
            block.append(f"{prefix}{key}: {encode_scalar(item[key])}")
        if not block:
            raise PatchError("新增服务端缺少字段")

        # 空列表时 end == header + 1，anchor 正好落在 servers: 行上
        anchor = end - 1
        while anchor > start and _is_blank_or_comment(self._lines[anchor]):
            anchor -= 1
        self._lines[anchor + 1 : anchor + 1] = block
        return PatchResult("mcp.servers[-1]", True)

    def remove_server(self, index: int) -> PatchResult:
        """删除第 ``index`` 个服务端，连同它上方紧邻的注释行。"""
        items = self._server_items()
        if not 0 <= index < len(items):
            raise PatchError(f"mcp.servers[{index}] 不存在")
        start, end = items[index]
        while start - 1 > 0 and self._lines[start - 1].lstrip().startswith("#"):
            start -= 1
        del self._lines[start:end]
        return PatchResult(f"mcp.servers[{index}]", True)


def write_config(path: Path, text: str, backup_dir: Path | None = None) -> Path | None:
    """原子写入 ``config.yaml``，并留一份 ``.bak``。

    Args:
        path: 目标配置文件。
        text: 完整的新内容。
        backup_dir: 备份目录；``None`` 表示与配置文件同目录。容器里单文件挂载时
            同目录不持久化（重建即丢），应由调用方指向挂载卷。

    Returns:
        备份文件路径；原文件不存在（首次生成）时为 ``None``。
    """
    backup: Path | None = None
    if path.exists():
        target = (backup_dir or path.parent).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        backup = target / (path.name + ".bak")
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)  # 含凭据，别让同机其它用户读到
        try:
            os.replace(temp_path, path)
        except OSError as exc:
            # 容器里常见：`-v ./config.yaml:/app/config.yaml` 是单文件 bind mount，
            # 内核不允许 rename 覆盖挂载点（EBUSY）。退回原地写——牺牲原子性，
            # 换来「网页能保存」；上面的 .bak 仍是最坏情况下的回滚点。
            _log.warning(f"atomic replace failed ({exc}), falling back to in-place write")
            temp_path.unlink(missing_ok=True)
            with open(path, "w", encoding="utf-8") as target:
                target.write(text)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return backup


__all__ = [
    "ConfigDocument",
    "PatchError",
    "PatchResult",
    "SERVER_FIELD_ORDER",
    "encode_flow_list",
    "encode_flow_map",
    "encode_scalar",
    "encode_string",
    "quote_string",
    "render_section",
    "write_config",
]
