"""控制台「运行日志」页接口：本次进程的内存日志环 + 日志文件尾读。

两个来源各有各的用处，所以都留着：

- **内存**（默认）：框架与业务日志都在里面，重启前的历史没有，但「刚才那一下」一定有；
  日志文件刚启动时还是空的，翻它反而看不到问题。
- **文件**：只收 ``stellar.*``（框架自己的 ``logs/running.log`` 是另一份），跨重启保留，
  用来追「昨天半夜是什么时候断的」。

列表只回**预览**（正文截到 ``PREVIEW_CHARS``，堆栈干脆不发），展开时按 ``id`` 再取全文：
日志一条能长到几千字，一屏几百条全量传，轮询与翻页都会变重。
分页用 ``offset``（跳过最新的几条），更早的行往下翻才要——同样是懒加载。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from stellar.core.logging import (
    LEVEL_RANK,
    LOG_DATEFMT,
    LogRing,
    get_logger,
    log_ring,
    select_entries,
)

_log = get_logger(stage="webui")

# 尾读上限：5MB 之外的行本来也不该是「最近的」，解析它们只是白烧 CPU
FILE_TAIL_BYTES = 5 * 1024 * 1024
FILE_MAX_LINES = 4000
MAX_ENTRIES = 500
# 列表里单条正文的预览长度；超出部分展开时才按 id 取
PREVIEW_CHARS = 600

# 与 ``LOG_FORMAT`` 一一对应；不匹配的行当作上一条的续行（异常堆栈就是这么落盘的）
_FILE_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(?P<level>[A-Z]+)\s+(?P<logger>\S+)\s+"
    r"session=(?P<session>\S*)\s+stage=(?P<stage>\S*)\s?(?P<msg>.*)$"
)
_LEVEL_BY_NAME = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARNING": "warn",
    "ERROR": "error",
    "CRITICAL": "error",
}


def _tail(path: Path, limit: int = FILE_MAX_LINES) -> list[tuple[int, str]]:
    """读文件末尾若干行，带上每行的字节偏移（``id`` 就是它，取全文时按偏移跳回去）。

    读不到（没配、没权限、还没有第一条）都返回空。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    start = max(0, size - FILE_TAIL_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            raw = handle.read()
    except OSError:
        return []

    items: list[tuple[int, str]] = []
    offset = start
    for chunk in raw.split(b"\n"):
        position = offset
        offset += len(chunk) + 1
        items.append((position, chunk.decode("utf-8", "replace")))
    if start > 0 and items:
        items = items[1:]  # 首行是从字节中间切的半截
    return items[-limit:]


def _entry_of(match: re.Match[str], entry_id: str) -> dict[str, Any]:
    try:
        ts = datetime.strptime(match["ts"], LOG_DATEFMT).timestamp()
    except ValueError:
        ts = 0.0
    return {
        "id": entry_id,
        "ts": ts,
        "level": _LEVEL_BY_NAME.get(match["level"], "info"),
        "logger": match["logger"],
        "session": match["session"] or "-",
        "stage": match["stage"] or "-",
        "msg": match["msg"],
        "exc": "",
    }


def file_entries(path: Path, keep: int = FILE_MAX_LINES) -> list[dict[str, Any]]:
    """把日志文件尾部解析成与内存环同构的条目（旧 → 新）。"""
    entries: list[dict[str, Any]] = []
    for offset, line in _tail(path, keep):
        match = _FILE_LINE.match(line)
        if match is None:
            if entries and line.strip():
                entries[-1]["msg"] += "\n" + line
            continue
        entries.append(_entry_of(match, f"f{offset}"))
    return entries


def file_entry(path: Path, entry_id: str) -> dict[str, Any] | None:
    """按 ``f<偏移>`` 取一条完整记录（含它后面的堆栈续行）。

    文件在两次请求之间滚动或截断时偏移可能已经对不上：解析不出来就返回 ``None``，
    页面提示「刷新后重试」，不拿一段错位的文本糊弄人。
    """
    if not entry_id.startswith("f"):
        return None
    try:
        offset = int(entry_id[1:])
    except ValueError:
        return None
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            raw = handle.read(FILE_TAIL_BYTES)
    except OSError:
        return None

    lines = raw.decode("utf-8", "replace").split("\n")
    match = _FILE_LINE.match(lines[0]) if lines else None
    if match is None:
        return None
    entry = _entry_of(match, entry_id)
    for line in lines[1:]:
        if _FILE_LINE.match(line):
            break
        entry["msg"] += "\n" + line
    return entry


def _preview(entry: dict[str, Any]) -> dict[str, Any]:
    """列表里的一条：正文截到预览长度，堆栈先不发，只报长度让前端知道「还有」。"""
    msg = entry["msg"]
    return {
        **entry,
        "msg": msg[:PREVIEW_CHARS],
        "exc": "",
        "chars": len(msg),
        "exc_chars": len(entry["exc"]),
        "clipped": len(msg) > PREVIEW_CHARS,
    }


class _LogsStateMixin:
    """运行日志页：读内存环或日志文件尾部，按级别 / 阶段 / 会话 / 关键词筛。"""

    def _ring(self) -> LogRing:
        """数据源；用例可以给 ``state.log_ring`` 注入一个独立的环，不碰进程全局。"""
        injected = getattr(self, "log_ring", None)
        return injected if isinstance(injected, LogRing) else log_ring()

    def _log_file(self) -> Path | None:
        settings = getattr(self, "settings", None)
        if settings is None:
            return None
        text = (settings.behavior.logging.file or "").strip()
        return Path(text).expanduser() if text else None

    def logs(self, params: dict[str, list[str]]) -> dict[str, Any]:
        def one(key: str, default: str = "") -> str:
            return (params.get(key) or [default])[0].strip()

        def number(key: str, default: int, low: int, high: int) -> int:
            try:
                value = int(one(key, str(default)))
            except ValueError:
                value = default
            return max(low, min(high, value))

        limit = number("limit", 100, 1, MAX_ENTRIES)
        offset = number("offset", 0, 0, 100000)
        level = one("level").lower()
        if level not in LEVEL_RANK:
            level = ""

        source = "file" if one("source") == "file" else "memory"
        path = self._log_file()
        if source == "file":
            if path is None:
                return {
                    "ok": True,
                    "source": source,
                    "available": False,
                    "reason": "logging.file 没配（只写控制台），没有可读的文件",
                    "entries": [],
                    "matched": 0,
                    "total": 0,
                    "stages": [],
                    "levels": {},
                    "file": "",
                    "capacity": 0,
                    "preview_chars": PREVIEW_CHARS,
                    "level_name": self._log_level(),
                }
            items = file_entries(path)
        else:
            items = self._ring()

        filters = {
            "level": level,
            "stage": one("stage"),
            "session": one("session"),
            "query": one("q"),
        }
        if isinstance(items, LogRing):
            entries, matched = items.entries(**filters, limit=limit, offset=offset)
            total = items.count()
            stages = items.stages()
            levels = items.level_counts()
            capacity = items.capacity
        else:
            entries, matched = select_entries(items, **filters, limit=limit, offset=offset)
            total = len(items)
            stages = sorted({item["stage"] for item in items})
            levels = {name: 0 for name in LEVEL_RANK}
            for item in items:
                levels[item["level"]] = levels.get(item["level"], 0) + 1
            capacity = 0

        return {
            "ok": True,
            "source": source,
            "available": True,
            "entries": [_preview(item) for item in entries],
            "matched": matched,
            "total": total,
            "stages": stages,
            "levels": levels,
            "file": str(path) if path else "",
            "capacity": capacity,
            "preview_chars": PREVIEW_CHARS,
            "level_name": self._log_level(),
        }

    def log_entry(self, params: dict[str, list[str]]) -> dict[str, Any]:
        """展开一条时取全文（正文 + 堆栈）；条目已被挤出环或文件滚动过就不给。"""

        def one(key: str, default: str = "") -> str:
            return (params.get(key) or [default])[0].strip()

        entry_id = one("id")
        if not entry_id:
            return {"ok": False, "message": "缺少日志 id"}

        if one("source") == "file":
            path = self._log_file()
            entry = file_entry(path, entry_id) if path is not None else None
            if entry is None:
                return {
                    "ok": False,
                    "available": path is not None,
                    "message": "这条日志已经不在文件里了，刷新列表再看",
                }
            return {"ok": True, "available": True, "entry": entry}

        entry = self._ring().get(entry_id)
        if entry is None:
            return {"ok": False, "available": True, "message": "这条日志已经滚出内存窗口，刷新列表再看"}
        return {"ok": True, "available": True, "entry": entry}

    def _log_level(self) -> str:
        settings = getattr(self, "settings", None)
        return (settings.behavior.logging.level or "").upper() if settings is not None else ""


__all__ = [
    "FILE_MAX_LINES",
    "FILE_TAIL_BYTES",
    "MAX_ENTRIES",
    "PREVIEW_CHARS",
    "file_entries",
    "file_entry",
]
