"""控制台前端资源的机器守卫：模板字符串里不许出现单反斜杠转义。

``template: `` 是模板字符串，JS 在解析时就把 ``\\r`` ``\\n`` 变成真换行。写在里面的
内联正则（``/\\r?\\n/``）到了运行时是跨行的半截正则，Vue 编译模板抛 SyntaxError，
整个视图空白且只在控制台留一行报错。正则和切分一律放进方法里。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "stellar" / "webui" / "assets" / "js"
TEMPLATE_START = re.compile(r"template:\s*`")
def _bad_escapes(block: str) -> list[str]:
    """模板字符串里真正会被吃掉的转义：``\\x`` 中 x 不是 ``\\`` `` ` `` ``$``。"""
    hits: list[str] = []
    idx = 0
    while idx < len(block):
        if block[idx] != "\\":
            idx += 1
            continue
        nxt = block[idx + 1] if idx + 1 < len(block) else ""
        if nxt in {"\\", "`", "$"}:
            idx += 2
            continue
        hits.append(block[idx : idx + 6])
        idx += 1
    return hits


def _template_blocks(source: str) -> list[tuple[int, str]]:
    """``(起始行号, 模板字符串内容)``：逐个取出 ``template: `` 后面的字面量。"""
    blocks: list[tuple[int, str]] = []
    for match in TEMPLATE_START.finditer(source):
        idx = match.end()
        depth = 1
        start = idx
        while idx < len(source) and depth:
            char = source[idx]
            if char == "\\":
                idx += 2
                continue
            if char == "`":
                depth -= 1
                if not depth:
                    break
            idx += 1
        blocks.append((source.count("\n", 0, start) + 1, source[start:idx]))
    return blocks


def _js_sources() -> list[Path]:
    return sorted(ASSETS.rglob("*.js"))


def test_template_literals_have_no_single_backslash_escape() -> None:
    hits: list[str] = []
    for path in _js_sources():
        source = path.read_text(encoding="utf-8")
        for line, block in _template_blocks(source):
            for offset, chunk in enumerate(block.split("\n")):
                for bad in _bad_escapes(chunk):
                    hits.append(f"{path.relative_to(ROOT)}:{line + offset} {bad!r}")
    assert not hits, "模板字符串里的单反斜杠转义会被吃掉，改用方法：\n" + "\n".join(hits)
