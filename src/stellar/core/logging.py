"""统一日志格式：注入 ``session_key`` / ``stage`` 默认值，并提供带上下文的 logger。

格式::

    <时间戳> INFO    stellar.llm session=group:1:2 stage=llm 收到响应

``DefaultFieldFilter`` 会为缺失的 ``session_key/stage/round/tool`` 填 ``-``，
因此任何 ``logger.info("x")`` 都不会因格式化缺字段而抛 KeyError。

同一份记录还会进进程内的 :class:`LogRing`，控制台「运行日志」页读它：
刚启动时日志文件还是空的，而「刚才那一下」只在内存里。
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import MutableMapping
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

DEFAULT_SESSION_KEY = "-"
DEFAULT_STAGE = "-"

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s session=%(session_key)s stage=%(stage)s %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

# 允许在日志里出现的上下文字段及其默认值
_DEFAULT_FIELDS: tuple[tuple[str, Any], ...] = (
    ("session_key", DEFAULT_SESSION_KEY),
    ("stage", DEFAULT_STAGE),
    ("round", "-"),
    ("tool", "-"),
)

_LOGGER_NAME = "stellar"

# 第三方库的 INFO 噪音（HTTP 请求日志会淹没会话日志），统一压到 WARNING
_NOISY_LOGGERS = ("httpx2", "httpx", "httpcore2", "httpcore", "mcp", "openai", "anyio", "asyncio")

# 控制台内存日志环：1500 行大约几百 KB，够回看一轮排障
LOG_RING_SIZE = 1500
# 单条消息与堆栈的截断长度：日志页是给人扫的，不是完整归档
LOG_TEXT_MAX = 4000

# 入库的级别只有四档：控制台按档位配色与过滤，INFO/WARNING 的细分没有意义
_LEVEL_NAMES = ((logging.ERROR, "error"), (logging.WARNING, "warn"), (logging.INFO, "info"))
LEVEL_RANK = {"debug": 0, "info": 1, "warn": 2, "error": 3}


def level_name(levelno: int) -> str:
    """把 ``logging`` 的数字级别折成四档之一。"""
    for threshold, name in _LEVEL_NAMES:
        if levelno >= threshold:
            return name
    return "debug"


def _clip(text: str, limit: int = LOG_TEXT_MAX) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _echoed_below_root(name: str) -> bool:
    """这条记录是不是已经被它自己的某层 logger 打印过（框架自带 handler 的那种）。

    只往上走到 root 之前：root 的 handler 正是当前这个，算进去等于把所有日志都判成重复。
    """
    root = logging.getLogger()
    probe: logging.Logger | None = logging.getLogger(name)
    while probe is not None and probe is not root:
        if probe.handlers:
            return True
        probe = probe.parent
    return False


class DefaultFieldFilter(logging.Filter):
    """为缺少上下文字段的日志记录补默认值，避免格式化异常。"""

    def filter(self, record: logging.LogRecord) -> bool:
        for field, default in _DEFAULT_FIELDS:
            if not hasattr(record, field) or getattr(record, field) in (None, ""):
                setattr(record, field, default)
        return True


class FrameworkEchoFilter(logging.Filter):
    """挡住「框架已经打过一遍」的记录，别让 root 再打印一次。

    ``amiyalog`` 给每个 logger 都挂了自己的 stdout + ``logs/running.log`` handler，
    而且没有关 ``propagate``：同一行既走它自己的 handler，又冒泡到 root——``docker logs``
    里就成了「一条带 ``[ QQGlobal][ INFO]``、一条是本项目格式」。只挡 root 这一层，
    不改 ``propagate``，免得动到别人对框架 handler 的预期。

    项目自己的 ``stellar.*`` 永远放行：那才是 root 该打的日志。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == _LOGGER_NAME or record.name.startswith(_LOGGER_NAME + "."):
            return True
        return not _echoed_below_root(record.name)


def select_entries(
    items: list[dict[str, Any]],
    *,
    level: str = "",
    stage: str = "",
    session: str = "",
    query: str = "",
    limit: int = 200,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """从「旧 → 新」的条目里挑出命中的，倒序返回 ``(条目, 命中数)``。

    内存环与日志文件尾读共用这一份过滤语义：两处各写一遍，筛出来的结果就会不一样。
    ``offset`` 是「跳过最新的几条」：控制台靠它往下翻更早的行（懒加载）。
    """
    floor = LEVEL_RANK.get(level.strip().lower(), 0)
    needle = query.strip().lower()
    wanted_stage = stage.strip()
    wanted_session = session.strip()
    hits: list[dict[str, Any]] = []
    for item in reversed(items):
        if LEVEL_RANK.get(item["level"], 1) < floor:
            continue
        if wanted_stage and item["stage"] != wanted_stage:
            continue
        if wanted_session and wanted_session not in f"{item['session']} {item['logger']}":
            continue
        if needle and needle not in f"{item['msg']} {item['logger']} {item['stage']}".lower():
            continue
        hits.append(item)
    start = max(0, offset)
    return hits[start : start + max(1, limit)], len(hits)


class LogRing:
    """进程内最近的日志行（有界、线程安全）。

    记录里不带异常堆栈以外的任何运行时对象：控制台的响应要能直接 ``json.dumps``。
    """

    def __init__(self, capacity: int = LOG_RING_SIZE) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=max(1, capacity))
        self._lock = threading.Lock()
        # 单调序号：条目被挤出环之后旧 id 自然失效，前端拿到「不在了」就重新拉列表
        self._seq = 0

    @property
    def capacity(self) -> int:
        return int(self._items.maxlen or 0)

    def append(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
        except Exception:  # 格式化失败也要留下「它出过一条日志」
            text = str(record.msg)
        exc = ""
        if record.exc_info:
            exc = _clip(logging.Formatter().formatException(record.exc_info))
        entry = {
            "ts": float(record.created),
            "level": level_name(record.levelno),
            "logger": record.name,
            "session": getattr(record, "session_key", None) or DEFAULT_SESSION_KEY,
            "stage": getattr(record, "stage", None) or DEFAULT_STAGE,
            "msg": _clip(text),
            "exc": exc,
        }
        with self._lock:
            self._seq += 1
            entry["id"] = f"m{self._seq}"
            self._items.append(entry)

    def clear(self) -> int:
        with self._lock:
            removed = len(self._items)
            self._items.clear()
        return removed

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def entries(
        self,
        *,
        level: str = "",
        stage: str = "",
        session: str = "",
        query: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """按过滤条件取最近的日志行（新 → 旧），返回 ``(条目, 命中数)``。"""
        with self._lock:
            snapshot = list(self._items)
        return select_entries(
            snapshot,
            level=level,
            stage=stage,
            session=session,
            query=query,
            limit=limit,
            offset=offset,
        )

    def get(self, entry_id: str) -> dict[str, Any] | None:
        """按 id 取一条完整记录（列表只发预览，展开时才来要全文）。"""
        with self._lock:
            for item in reversed(self._items):
                if item.get("id") == entry_id:
                    return item
        return None


    def stages(self) -> list[str]:
        with self._lock:
            return sorted({item["stage"] for item in self._items})

    def level_counts(self) -> dict[str, int]:
        counts = {"debug": 0, "info": 0, "warn": 0, "error": 0}
        with self._lock:
            for item in self._items:
                counts[item["level"]] = counts.get(item["level"], 0) + 1
        return counts


class _RingHandler(logging.Handler):
    """把记录塞进 :class:`LogRing`；写不进去也不能影响业务。"""

    def __init__(self, ring: LogRing) -> None:
        super().__init__(logging.DEBUG)
        self.ring = ring

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.ring.append(record)
        except Exception:  # 环形缓冲满了、字段坏了都不该让日志抛给调用方
            self.handleError(record)


_LOG_RING: LogRing | None = None


def log_ring() -> LogRing:
    """取进程内的日志环（第一次调用时创建，装配前后是同一个实例）。"""
    global _LOG_RING
    if _LOG_RING is None:
        _LOG_RING = LogRing(LOG_RING_SIZE)
    return _LOG_RING


def _reset_filters(handler: logging.Handler) -> None:
    for existing in list(handler.filters):
        if isinstance(existing, DefaultFieldFilter | FrameworkEchoFilter):
            handler.removeFilter(existing)


def _attach_ring() -> None:
    """给 root 挂一个日志环 handler（幂等）。挂 root 才能连框架的日志一起收到。"""
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, _RingHandler):
            return
    root.addHandler(_RingHandler(log_ring()))


def setup_logging(
    level: str = "INFO",
    fmt: str = LOG_FORMAT,
    log_file: str | None = None,
) -> None:
    """初始化根 logger（幂等：重复调用不会叠加 handler）。

    ``log_file`` 非空时，额外给 ``stellar`` logger 挂一个滚动文件。为什么不挂 root：
    ``amiyabot`` 自己已经往 ``logs/running.log`` 写同一批框架日志，而且它的 logger
    会 propagate 到 root——挂 root 会把框架消息在文件里重复一遍，反而更难查。
    """
    root = logging.getLogger()
    numeric_level = getattr(logging, str(level).upper(), logging.INFO)

    handler_found = False
    for handler in root.handlers:
        if getattr(handler, "_stellar_managed", False):
            handler_found = True
            handler.setFormatter(logging.Formatter(fmt, datefmt=LOG_DATEFMT))
            _reset_filters(handler)
            handler.addFilter(DefaultFieldFilter())
            handler.addFilter(FrameworkEchoFilter())

    if not handler_found:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(fmt, datefmt=LOG_DATEFMT))
        handler.addFilter(DefaultFieldFilter())
        handler.addFilter(FrameworkEchoFilter())
        # 打标记，便于测试/重复调用时识别本项目安装的 handler
        handler._stellar_managed = True
        root.addHandler(handler)

    root.setLevel(numeric_level)
    _attach_ring()

    # 第三方库降噪：仅在 DEBUG 级别时保留其 INFO 日志，方便排障
    noisy_level = logging.DEBUG if numeric_level <= logging.DEBUG else logging.WARNING
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(noisy_level)

    if log_file:
        _attach_file_handler(log_file, fmt, numeric_level)


# 已挂载的文件 handler 路径。用模块级状态而不是给 handler 打标记：
# ``setattr(handler, 常量, …)`` 会触发 ruff B010，而这个标记没有任何动态语义。
_FILE_LOG_PATH: str | None = None


def _attach_file_handler(path: str, fmt: str, level: int) -> None:
    """给 ``stellar`` logger 挂滚动文件；写不进去就静默跳过。

    日志落盘失败（只读挂载、目录无权限、磁盘满）绝不能拖垮机器人：
    它只影响事后排障，不影响这一轮回不回消息。
    """
    global _FILE_LOG_PATH

    base = logging.getLogger(_LOGGER_NAME)
    if _FILE_LOG_PATH == path:
        return

    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            target,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    except OSError:
        return

    handler.setFormatter(logging.Formatter(fmt, datefmt=LOG_DATEFMT))
    handler.addFilter(DefaultFieldFilter())
    handler.setLevel(level)
    base.addHandler(handler)
    _FILE_LOG_PATH = path


class _ContextLogger(logging.LoggerAdapter):
    """在每条日志上附加 ``session_key`` / ``stage``。"""

    def process(
        self,
        msg: Any,
        kwargs: MutableMapping[str, Any],
    ) -> tuple[Any, MutableMapping[str, Any]]:
        extra = dict(self.extra or {})
        # 调用方可通过 extra= 覆盖上下文（例如跨会话复用 logger 时）
        extra.update(kwargs.get("extra") or {})
        kwargs["extra"] = extra
        return msg, kwargs


def get_logger(session_key: str = DEFAULT_SESSION_KEY, stage: str = DEFAULT_STAGE) -> logging.LoggerAdapter:
    """取一个带 ``session_key`` 与 ``stage`` 上下文的 logger。

    logger 名为 ``stellar`` 或 ``stellar.<stage>``，便于按阶段过滤。
    """
    name = _LOGGER_NAME if stage in (DEFAULT_STAGE, None) else f"{_LOGGER_NAME}.{stage}"
    base = logging.getLogger(name)
    return _ContextLogger(base, {"session_key": session_key or DEFAULT_SESSION_KEY, "stage": stage or DEFAULT_STAGE})


__all__ = [
    "DEFAULT_SESSION_KEY",
    "DEFAULT_STAGE",
    "DefaultFieldFilter",
    "FrameworkEchoFilter",
    "LEVEL_RANK",
    "LOG_DATEFMT",
    "LOG_FORMAT",
    "LOG_RING_SIZE",
    "LOG_TEXT_MAX",
    "LogRing",
    "get_logger",
    "level_name",
    "log_ring",
    "select_entries",
    "setup_logging",
]
