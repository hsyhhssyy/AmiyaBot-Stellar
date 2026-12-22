"""日志落盘：结构化日志必须能被 grep 到。

为什么单独测这个：``logs/running.log`` 是框架自己写的文件，里面**没有**一行
``stellar.*``。线上排障时按习惯去翻那个文件，会得到「一切正常」的错觉——
参与度、工具调用、降级原因全都不在里面。

另外两条也锁在这里：框架日志不许在 root 上重复打一遍（同一行两种格式），
以及控制台「运行日志」页读的内存环确实收到了框架与业务两边的记录。
"""

from __future__ import annotations

import io
import logging
import sys
from pathlib import Path

import pytest

from stellar.core import logging as stellar_logging
from stellar.core.logging import LogRing, get_logger, log_ring, setup_logging

FRAMEWORK_LOGGER = "AmiyaFramework"


@pytest.fixture(autouse=True)
def _detach_file_handler():
    """用例结束后摘掉文件 handler，否则后续用例会往已删除的临时目录写。"""
    yield
    base = logging.getLogger("stellar")
    for handler in list(base.handlers):
        base.removeHandler(handler)
        handler.close()
    # 幂等标记也要一起清：否则下一个用例传新路径时会被当成「已挂载」直接跳过
    stellar_logging._FILE_LOG_PATH = None


@pytest.fixture(autouse=True)
def _reset_ring():
    """内存环是进程级单例：用例之间不清干净，断言会看到上一条用例的行。"""
    log_ring().clear()
    logging.getLogger(FRAMEWORK_LOGGER).handlers.clear()
    yield
    log_ring().clear()
    logging.getLogger(FRAMEWORK_LOGGER).handlers.clear()


def _root_buffer() -> io.StringIO:
    """把本项目的 root handler 换成内存流，用来数「这一行被打了几遍」。"""
    for handler in logging.getLogger().handlers:
        if getattr(handler, "_stellar_managed", False) and isinstance(handler, logging.StreamHandler):
            stream = io.StringIO()
            handler.setStream(stream)
            return stream
    pytest.fail("root 上没有本项目安装的 handler")


def _framework_logger() -> logging.Logger:
    """模拟 amiyalog：自己有 handler、又不关 propagate 的框架 logger。"""
    logger = logging.getLogger(FRAMEWORK_LOGGER)
    logger.setLevel(logging.INFO)
    logger.addHandler(logging.StreamHandler(io.StringIO()))
    logger.propagate = True
    return logger


def test_setup_logging_writes_stellar_lines_to_file(tmp_path: Path) -> None:
    """默认级别下，业务日志必须真的落到文件里。"""
    target = tmp_path / "nested" / "stellar.log"
    setup_logging("INFO", log_file=str(target))

    get_logger("group:1", stage="ambient").info("silent reason=low_confidence score=0.46")

    for handler in logging.getLogger("stellar").handlers:
        handler.flush()

    text = target.read_text(encoding="utf-8")
    assert "session=group:1" in text
    assert "stage=ambient" in text
    assert "score=0.46" in text
    assert "None" not in text, "缺失字段必须被 DefaultFieldFilter 补成 -"


def test_setup_logging_is_idempotent_for_file_handler(tmp_path: Path) -> None:
    """重复初始化不能叠加 handler（否则每行日志写两遍）。"""
    target = tmp_path / "stellar.log"
    setup_logging("INFO", log_file=str(target))
    setup_logging("INFO", log_file=str(target))

    assert len(logging.getLogger("stellar").handlers) == 1


def test_unwritable_log_file_does_not_raise() -> None:
    """日志落盘失败只影响排障，不能拖垮机器人。"""
    setup_logging("INFO", log_file="/proc/definitely/not/writable/stellar.log")
    assert logging.getLogger("stellar").handlers == []


# ---------------------------------------------------------------------------
# 去重：框架自带 handler 的行不再经 root 打印第二遍
# ---------------------------------------------------------------------------


def test_framework_line_is_printed_once() -> None:
    """框架自己打过的行只出现在它自己的 handler 里，root 不再重复一份。"""
    setup_logging("INFO")
    root_buffer = _root_buffer()
    framework = _framework_logger()
    own = framework.handlers[0].stream

    framework.info("框架的一行 message=ok")

    assert own.getvalue().count("框架的一行") == 1, "框架自己的 handler 应当照常输出"
    assert root_buffer.getvalue().count("框架的一行") == 0, "root 不应重复打印框架日志"


def test_stellar_line_still_printed_once() -> None:
    """去重不能把项目自己的日志一起吞掉：它只经 root 打印一次。"""
    setup_logging("INFO")
    root_buffer = _root_buffer()

    get_logger("group:1", stage="llm").info("业务的一行 tokens=12")

    assert root_buffer.getvalue().count("业务的一行") == 1


def test_logger_without_handlers_still_reaches_root() -> None:
    """没有自带 handler 的库（httpx 之类）照旧经 root 输出，不受去重影响。"""
    setup_logging("INFO")
    root_buffer = _root_buffer()

    logging.getLogger("httpx").warning("第三方的一行")

    assert root_buffer.getvalue().count("第三方的一行") == 1


def test_ring_handler_is_attached_once() -> None:
    """热重载会再调一次 setup_logging：日志环不能跟着叠成两份。"""
    setup_logging("INFO")
    setup_logging("INFO")

    handlers = [item for item in logging.getLogger().handlers if isinstance(item, stellar_logging._RingHandler)]
    assert len(handlers) == 1


# ---------------------------------------------------------------------------
# 内存环：控制台「运行日志」页的数据源
# ---------------------------------------------------------------------------


def test_ring_collects_business_and_framework_lines() -> None:
    """两边都要进环：排障时缺哪一边都不完整。"""
    setup_logging("INFO")
    framework = _framework_logger()

    get_logger("group:1", stage="ambient").info("would_join reason=question")
    framework.info("框架的一行")

    entries, matched = log_ring().entries(limit=10)
    assert matched == 2
    messages = [item["msg"] for item in entries]
    assert any("would_join" in text for text in messages)
    assert any("框架的一行" in text for text in messages)
    # 新 → 旧：最后写的排在最前
    assert messages[0] == "框架的一行"


def test_ring_filters_by_level_stage_session_and_keyword() -> None:
    setup_logging("INFO")
    ring = log_ring()
    get_logger("group:1", stage="ambient").info("would_join reason=question")
    get_logger("group:2", stage="llm").warning("llm timeout after 30s")
    get_logger("group:1", stage="llm").error("llm failed")

    only_warn = ring.entries(level="warn")[0]
    assert [item["level"] for item in only_warn] == ["error", "warn"]

    assert [item["session"] for item in ring.entries(stage="llm")[0]] == ["group:1", "group:2"]
    assert [item["stage"] for item in ring.entries(query="timeout")[0]] == ["llm"]
    assert len(ring.entries(session="group:1")[0]) == 2
    assert ring.stages() == ["ambient", "llm"]
    assert ring.level_counts() == {"debug": 0, "info": 1, "warn": 1, "error": 1}


def test_ring_ids_are_unique_and_lookup_works() -> None:
    """列表按 id 取全文：id 必须唯一，被挤出环的旧 id 取不到。"""
    ring = LogRing(3)
    for index in range(5):
        ring.append(_record(f"第 {index} 条"))

    entries, _ = ring.entries(limit=3)
    ids = [item["id"] for item in entries]
    assert len(set(ids)) == 3
    assert ring.get(ids[0])["msg"] == entries[0]["msg"]
    assert ring.get("m0") is None


def test_ring_drops_oldest_when_full() -> None:
    """有界：满了丢最旧的一条，内存不会随运行时长长。"""
    ring = LogRing(3)
    for index in range(5):
        ring.append(_record(f"第 {index} 条"))
    assert ring.count() == 3
    assert [item["msg"] for item in ring.entries()[0]] == ["第 4 条", "第 3 条", "第 2 条"]


def _record(text: str, level: int = logging.INFO, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("stellar.test", level, __file__, 1, text, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_ring_keeps_traceback_text() -> None:
    """堆栈要留：日志页看到「哪个函数抛的」才算排障线索。"""
    ring = LogRing(5)
    try:
        raise ValueError("坏掉了")
    except ValueError:
        record = logging.LogRecord("stellar.test", logging.ERROR, __file__, 1, "调用失败", None, None)
        record.exc_info = sys.exc_info()
    ring.append(record)

    entry = ring.entries()[0][0]
    assert "调用失败" in entry["msg"]
    assert "ValueError" in entry["exc"]
