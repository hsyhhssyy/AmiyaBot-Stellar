"""回复记录：一条消息从进来到发出去，中间发生了什么。

控制台的「回复记录」页读的就是这里。三条约束：

1. **标准库 only**：本模块属于 core 层，不能牵出第三方依赖，否则离线测试就废了；
2. **旁路**：记录坏掉绝不能影响回复——``commit`` 内部吞掉全部异常，落盘走后台线程；
3. **结构只有一处**：:meth:`ReplyJournal.begin` 定义记录的全部字段，
   接口与前端都按这份形状读，别在别处另造字段名。

一条记录有两个层次：

- **摘要字段**（``inbound`` / ``context`` / ``agent`` / ``outbound``）：列表与统计用，
  形状固定，便于聚合；
- **事件流**（``trace``）：按时间排的完整链路，每个事件带相对起点的时间偏移、
  阶段、事件名、级别、一句话摘要与任意 ``data`` 载荷。排障时先看它——
  摘要只能说明「结果是什么」，事件流说明「第几步、拿到了什么、为什么走了这一支」。

记录只放**已经脱敏的展示信息**：图片只留数量与截断后的 URL，工具结果只留预览，
系统提示词按 :data:`SYSTEM_LIMIT` 截断——这个页面能看见凭据以外的全部上下文，
但不会因为它把一份完整的提示词复制到磁盘。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from uuid import uuid4

from stellar.core.contracts import RequestContext
from stellar.core.logging import get_logger

_log = get_logger(stage="journal")

# 单字段截断上限：够看清「模型看到了什么」，又不至于让一份记录变成几百 KB
SYSTEM_LIMIT = 20_000
BLOCK_LIMIT = 8_000
ANSWER_LIMIT = 8_000
REASONING_LIMIT = 4_000
ARGS_LIMIT = 3_000
RESULT_LIMIT = 2_000
TEXT_LIMIT = 4_000
# 单条对话消息（含系统提示词）在事件流里的上限：一次请求的 messages 有十来条，
# 每条都按 SYSTEM_LIMIT 存会让一份记录直接上兆。
MESSAGE_LIMIT = 16_000
# 事件流上限：单条记录最多保留多少个事件。超出只累加 trace_dropped，
# 不截断已有事件——排障要的是「从进到出」的完整顺序，砍头砍尾都读不通。
TRACE_LIMIT = 300
# 单个事件 data 的序列化上限：工具结果与 messages 快照都可能很长
DATA_LIMIT = 60_000
# 一条记录的事件 data 总量上限：单事件上限管不住「很多个中等问题」，
# 而详情接口是整条记录一次返回的——上万字的 data 多了，页面和内存一起卡。
# 超出后事件本身照记（链路不能断），只把 data 换成一句说明。
TRACE_BYTES = 240_000

# 事件级别：前端按它排序高亮，warn 以上默认不折叠
LEVEL_DEBUG = "debug"
LEVEL_INFO = "info"
LEVEL_WARN = "warn"
LEVEL_ERROR = "error"

_LEVEL_ORDER = {LEVEL_DEBUG: 0, LEVEL_INFO: 1, LEVEL_WARN: 2, LEVEL_ERROR: 3}

# 记录状态：只有这四种，前端按它上色
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"

# 记录模式：这条消息为什么会被处理
MODE_ANSWER = "answer"  # 被点名 / 私聊，走完整 Agent
MODE_JOIN = "join"  # 旁听后的主动接话
MODE_COMMAND = "command"  # /reset、/style、/memory 等确定性命令
MODE_SKIP = "skip"  # 判定了但不该回（静默期、空消息、复读……）


def clip(text: str, limit: int) -> str:
    """截断长文本并注明省略了多少字（比静默截断更好核对）。"""
    value = text or ""
    if limit <= 0 or len(value) <= limit:
        return value
    return f"{value[:limit]}…（截断 {len(value) - limit} 字）"


def _shrink(data: Any) -> tuple[Any, int]:
    """把事件的 data 压到可落盘的体积，返回 ``(data, 序列化长度)``。"""
    if data is None:
        return None, 0
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"_unserialisable": type(data).__name__}, 0
    if len(text) <= DATA_LIMIT:
        return data, len(text)
    return {"_truncated": len(text), "preview": text[:DATA_LIMIT]}, DATA_LIMIT


def emit(
    trace: Any = None,
    stage: str = "",
    name: str = "",
    *,
    summary: str = "",
    level: str = LEVEL_INFO,
    data: Any = None,
) -> None:
    """调用一次事件出口（``TraceSink``）；出口为空或抛异常都静默。

    Agent 与判官都只拿到这个回调，不需要知道记录存在哪儿。打点失败必须吞掉——
    它不能反过来让一次回复失败。
    """
    if trace is None:
        return
    try:
        trace(stage, name, summary=summary, level=level, data=data)
    except Exception as exc:  # 记录是旁路
        _log.debug(f"trace sink failed err={type(exc).__name__}: {exc}")


def event(
    rec: dict[str, Any] | None,
    stage: str,
    name: str,
    *,
    summary: str = "",
    level: str = LEVEL_INFO,
    data: Any = None,
) -> None:
    """往记录里追加一个链路事件（旁路：``rec`` 为空或内部出错时静默返回）。

    Args:
        stage: 粗粒度阶段（``recv`` / ``gate`` / ``context`` / ``llm`` / ``tool`` /
            ``post`` / ``send`` / ``memory``）。前端按它分组过滤。
        name: 机器可读的事件名（``inbound`` / ``request`` / ``chunk``）。
            **不要用一句话当名字**：名字要能聚合，摘要才是给人读的。
        summary: 一行人类可读的说明，列表与折叠态只显示它。
        level: ``debug`` / ``info`` / ``warn`` / ``error``；warn 以上前端默认展开。
        data: 这一步的输入输出。键名保持稳定，排障脚本会按它取字段。
    """
    if rec is None:
        return
    try:
        trace = rec.get("trace")
        if not isinstance(trace, list):
            return
        if len(trace) >= TRACE_LIMIT:
            rec["trace_dropped"] = int(rec.get("trace_dropped") or 0) + 1
            return
        payload, size = _shrink(data)
        used = int(rec.get("trace_bytes") or 0)
        if size and used + size > TRACE_BYTES:
            # 事件本身照记：链路少一步比少一份 data 更难排
            payload = {"_skipped": f"记录 data 已达上限（已用 {used} 字符），这一步只留摘要"}
            rec["trace_data_skipped"] = int(rec.get("trace_data_skipped") or 0) + 1
            size = 0
        rec["trace_bytes"] = used + size
        trace.append(
            {
                "seq": len(trace) + 1,
                # 相对记录起点的毫秒偏移：前端不用自己算时区，也能看出「卡在哪一段」
                "t": max(0, int((time.time() - float(rec.get("ts") or time.time())) * 1000)),
                "stage": stage,
                "event": name,
                "level": level if level in _LEVEL_ORDER else LEVEL_INFO,
                "summary": clip(summary, TEXT_LIMIT),
                "data": payload,
            }
        )
    except Exception as exc:  # 记录是旁路
        _log.debug(f"event skipped err={type(exc).__name__}: {exc}")


def short_urls(urls: list[str], limit: int = 12) -> list[str]:
    """图片 URL 只留前若干条并压成一行：data URL 可能长达几十万字符。"""
    out: list[str] = []
    for url in urls[:limit]:
        text = str(url)
        if len(text) > 120 and text.startswith("data:"):
            out.append(f"{text[:60]}…(base64 {len(text)} 字符)")
        else:
            out.append(text)
    if len(urls) > limit:
        out.append(f"…另有 {len(urls) - limit} 条")
    return out


class ReplyJournal:
    """最近的回复记录（内存环形缓冲 + 可选 JSONL 归档）。

    Args:
        capacity: 内存里保留多少条；``0`` 表示整体关闭记录。
        path: JSONL 归档路径；``None`` 表示不落盘（重启即丢）。
        max_bytes: 单个归档文件的上限，超过就轮转成 ``<name>.1``。
        backups: 保留几个轮转文件。
    """

    def __init__(
        self,
        capacity: int = 500,
        path: str | os.PathLike[str] | None = None,
        *,
        max_bytes: int = 8 * 1024 * 1024,
        backups: int = 2,
    ) -> None:
        self.capacity = max(0, int(capacity))
        self.path = Path(path).expanduser() if path else None
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.backups = max(0, int(backups))
        self._items: deque[dict[str, Any]] = deque(maxlen=max(1, self.capacity))
        self._lock = threading.Lock()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._writer: threading.Thread | None = None
        self._file_ok = True
        self._dir_failed = False
        self.started_at = time.time()

        if self.capacity and self.path is not None:
            self._load_tail()

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """是否记录（``webui.record_capacity=0`` 时整体关闭）。"""
        return self.capacity > 0

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def summaries(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str = "",
        mode: str = "",
        channel: str = "",
        query: str = "",
        session_key: str = "",
        account: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        """按时间倒序取一页摘要；返回 ``(本页, 命中总数)``。"""
        matched = [
            item
            for item in self._snapshot()
            if _matches(item, status, mode, channel, query, session_key, account)
        ]
        start = max(0, int(offset))
        size = max(1, min(200, int(limit)))
        page = [summary_of(item) for item in matched[start : start + size]]
        return page, len(matched)

    def get(self, record_id: str) -> dict[str, Any] | None:
        """取一条完整记录（含全部上下文块与工具轨迹）。"""
        target = (record_id or "").strip()
        if not target:
            return None
        for item in self._snapshot():
            if item.get("id") == target:
                return item
        return None

    def stats(self) -> dict[str, Any]:
        """给控制台的聚合指标（按当前内存里的记录算）。"""
        items = self._snapshot()
        durations = sorted(int(item.get("ms") or 0) for item in items if item.get("status") != STATUS_SKIPPED)
        status: dict[str, int] = {}
        mode: dict[str, int] = {}
        tokens = 0
        tools = 0
        tools_failed = 0
        servers: dict[str, int] = {}
        for item in items:
            status[item.get("status") or STATUS_OK] = status.get(item.get("status") or STATUS_OK, 0) + 1
            mode[item.get("mode") or MODE_ANSWER] = mode.get(item.get("mode") or MODE_ANSWER, 0) + 1
            agent = item.get("agent") or {}
            for call in agent.get("llm_calls") or []:
                tokens += int(call.get("total_tokens") or 0)
            for call in agent.get("tool_calls") or []:
                tools += 1
                if not call.get("ok"):
                    tools_failed += 1
                name = str(call.get("server") or "-")
                servers[name] = servers.get(name, 0) + 1

        return {
            "total": len(items),
            "status": status,
            "mode": mode,
            "skipped": status.get(STATUS_SKIPPED, 0),
            "answered": len(items) - status.get(STATUS_SKIPPED, 0),
            "errors": status.get(STATUS_ERROR, 0),
            "degraded": status.get(STATUS_DEGRADED, 0),
            "avg_ms": round(sum(durations) / len(durations)) if durations else 0,
            "p50_ms": _percentile(durations, 0.50),
            "p95_ms": _percentile(durations, 0.95),
            "max_ms": durations[-1] if durations else 0,
            "tokens": tokens,
            "tool_calls": tools,
            "tool_failures": tools_failed,
            "servers": servers,
            "first_ts": items[-1].get("ts") if items else 0,
            "last_ts": items[0].get("ts") if items else 0,
            "capacity": self.capacity,
            "file": str(self.path) if self.path else "",
        }

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def begin(self, ctx: RequestContext, *, mode: str = MODE_ANSWER, origin: str = "") -> dict[str, Any] | None:
        """开一条记录，返回可随意改写的 dict；关闭记录时返回 ``None``。

        内部异常一律降级为「这次不记」：调用方在消息处理路径上，不能因为记录
        把一条正常消息打断。
        """
        if not self.enabled:
            return None
        try:
            return self._new(ctx, mode, origin)
        except Exception as exc:  # 记录是旁路
            _log.debug(f"record begin skipped err={type(exc).__name__}: {exc}")
            return None

    def _new(self, ctx: RequestContext, mode: str, origin: str) -> dict[str, Any]:
        now = time.time()
        return {
            "id": f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{uuid4().hex[:6]}",
            "ts": now,
            "ended": 0.0,
            "ms": 0,
            "status": STATUS_OK,
            "mode": mode,
            "origin": origin or ctx.origin,
            "session_key": ctx.session_key,
            "account_id": ctx.account_id or "",
            "account_name": ctx.account_name or "",
            "channel": ctx.channel,
            "channel_id": ctx.channel_id or "",
            "guild_id": ctx.guild_id or "",
            "message_id": ctx.message_id or "",
            "user": {
                "id": ctx.user_id or "",
                "name": ctx.nickname or "",
                "admin": bool(ctx.is_admin),
            },
            "inbound": {
                "text": clip(ctx.text or "", TEXT_LIMIT),
                "chars": len(ctx.text or ""),
                "voice": bool(ctx.has_voice),
                "has_image": bool(ctx.has_image),
                "images": short_urls(list(ctx.image_urls)),
                # 引用图也算入向图片：拼提示词时它们排在前面
                "image_count": len(ctx.image_urls) + len(ctx.quoted_images),
                "at_target": list(ctx.at_target),
                "reference_id": ctx.reference_message_id or "",
                "quoted": {
                    "kind": ctx.quoted_kind or "",
                    "sender": ctx.quoted_sender or "",
                    "text": clip(ctx.quoted_text or "", TEXT_LIMIT),
                    "chars": len(ctx.quoted_text or ""),
                    "image_count": len(ctx.quoted_images),
                }
                if ctx.has_quoted
                else None,
                "prompt": "",
            },
            "trigger": {
                "origin": origin or ctx.origin,
                "action": "",
                "reason": "",
                "confidence": None,
                "score": None,
                "willingness": None,
                "reply_chain": 0,
                "focus": "",
                "judge": "",
            },
            "context": {
                "history": 0,
                "system": "",
                "style": "",
                "memory": "",
                "group": "",
                "chars": {},
            },
            "agent": None,
            "outbound": {
                "text": "",
                "chars": 0,
                "chunks": [],
                "images": [],
                "buttons": [],
                "voice": None,
                "ticket": "",
                "at": False,
                "model_voice": False,
            },
            "error": None,
            "stages": [],
            "notes": [],
            # 完整链路：由 :func:`event` 追加，按发生顺序，不排序
            "trace": [],
            "trace_dropped": 0,
            "trace_bytes": 0,
            "trace_data_skipped": 0,
        }

    def commit(self, record: dict[str, Any] | None, *, ms: int = 0) -> None:
        """收尾并入库。任何异常都吞掉——记录是旁路，不能反过来打断回复。"""
        if record is None or not self.enabled:
            return
        try:
            record["ended"] = time.time()
            record["ms"] = int(ms or (record["ended"] - float(record.get("ts") or record["ended"])) * 1000)
            if record.get("status") == STATUS_OK and record.get("error"):
                record["status"] = STATUS_ERROR
            with self._lock:
                self._items.appendleft(record)
            self._persist(record)
        except Exception as exc:  # 记录失败只记一条 debug
            _log.debug(f"record commit skipped err={type(exc).__name__}: {exc}")

    def clear(self) -> int:
        """清空内存里的记录（归档文件不动）。返回清掉的条数。"""
        with self._lock:
            removed = len(self._items)
            self._items.clear()
        return removed

    def close(self) -> None:
        """等待后台写盘线程收尾（重复调用安全）。"""
        thread = self._writer
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout=2.0)
        self._writer = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._items)

    def _persist(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:
            _log.debug(f"record serialise failed err={type(exc).__name__}: {exc}")
            return
        if self._writer is None:
            self._writer = threading.Thread(target=self._write_loop, name="stellar-journal", daemon=True)
            self._writer.start()
        self._queue.put(line + "\n")

    def _write_loop(self) -> None:
        """后台串行写：一条记录一次 append，攒不到批量也不阻塞事件循环。"""
        while True:
            line = self._queue.get()
            if line is None:
                return
            self._write_line(line)

    def _write_line(self, line: str) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            with self.path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        except OSError as exc:
            # 只在第一次失败时告警：磁盘满/只读挂载会持续失败，刷日志没有意义
            if self._file_ok:
                self._file_ok = False
                _log.warning(f"record file write failed path={self.path} err={exc}, records stay in memory")
        except Exception as exc:
            if self._file_ok:
                self._file_ok = False
                _log.warning(f"record file write failed path={self.path} err={type(exc).__name__}: {exc}")

    def _rotate_if_needed(self) -> None:
        if self.path is None or self.backups <= 0:
            return
        try:
            if not self.path.exists() or self.path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        for index in range(self.backups, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if index == self.backups and source.exists():
                source.unlink(missing_ok=True)
            elif source.exists():
                target = self.path.with_name(f"{self.path.name}.{index + 1}")
                source.replace(target)
        try:
            self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        except OSError as exc:
            _log.debug(f"record rotate failed err={type(exc).__name__}: {exc}")

    def _load_tail(self) -> None:
        """启动时把归档末尾的若干条读回内存：重启后仍能看到上一次运行的记录。"""
        if self.path is None or not self.path.is_file():
            return
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            _log.warning(f"record file read failed path={self.path} err={exc}")
            return
        loaded: list[dict[str, Any]] = []
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except ValueError:
                continue  # 断电留下的半行：跳过，不影响其余记录
            if isinstance(item, dict) and item.get("id"):
                loaded.append(item)
        for item in loaded[-self.capacity :]:
            self._items.appendleft(item)
        _log.info(f"records loaded count={len(self._items)} path={self.path}")


def _matches(
    item: dict[str, Any], status: str, mode: str, channel: str, query: str, session_key: str, account: str = ""
) -> bool:
    if status and item.get("status") != status:
        return False
    if mode and item.get("mode") != mode:
        return False
    if channel and item.get("channel") != channel:
        return False
    if session_key and item.get("session_key") != session_key:
        return False
    if account and item.get("account_id") != account and item.get("account_name") != account:
        return False
    if not query:
        return True
    needle = query.lower()
    haystack = " ".join(
        [
            str((item.get("inbound") or {}).get("text") or ""),
            str((item.get("outbound") or {}).get("text") or ""),
            str((item.get("user") or {}).get("name") or ""),
            str((item.get("user") or {}).get("id") or ""),
            str(item.get("session_key") or ""),
            str(item.get("channel_id") or ""),
            str(item.get("account_id") or ""),
            str(item.get("account_name") or ""),
        ]
    ).lower()
    return needle in haystack


def summary_of(item: dict[str, Any]) -> dict[str, Any]:
    """一条记录的列表视图：只带列表要用的字段，详情另取。"""
    inbound = item.get("inbound") or {}
    outbound = item.get("outbound") or {}
    agent = item.get("agent") or {}
    error = item.get("error") or {}
    calls = agent.get("tool_calls") or []
    tokens = sum(int(call.get("total_tokens") or 0) for call in (agent.get("llm_calls") or []))
    trace = item.get("trace") or []
    levels: dict[str, int] = {}
    for entry in trace:
        level = str(entry.get("level") or LEVEL_INFO)
        levels[level] = levels.get(level, 0) + 1
    last = trace[-1] if trace else {}
    return {
        "id": item.get("id"),
        "ts": item.get("ts"),
        "ms": item.get("ms"),
        "status": item.get("status"),
        "status_text": item.get("status_text") or "",
        "mode": item.get("mode"),
        "account_id": item.get("account_id") or "",
        "account_name": item.get("account_name") or "",
        "origin": item.get("origin"),
        "session_key": item.get("session_key") or "",
        "channel": item.get("channel") or "",
        "channel_id": item.get("channel_id") or "",
        "user": item.get("user") or {},
        "text": clip(str(inbound.get("text") or ""), 200),
        "reply": clip(str(outbound.get("text") or ""), 200),
        "images_in": inbound.get("image_count") or 0,
        "images_out": len(outbound.get("images") or []),
        "voice": bool(inbound.get("voice")) or bool(outbound.get("voice")),
        "rounds": agent.get("rounds") or 0,
        "tools": len(calls),
        "tool_failures": sum(1 for call in calls if not call.get("ok")),
        "tokens": tokens,
        "degraded": bool(agent.get("degraded")),
        "reason": agent.get("reason") or "",
        "error": str(error.get("type") or ""),
        "notes": item.get("notes") or [],
        # 列表上显示「卡在哪一步」，比只显示状态更能定位问题
        "trace": len(trace),
        "trace_dropped": int(item.get("trace_dropped") or 0),
        "trace_bytes": int(item.get("trace_bytes") or 0),
        "trace_data_skipped": int(item.get("trace_data_skipped") or 0),
        "warnings": levels.get(LEVEL_WARN, 0) + levels.get(LEVEL_ERROR, 0),
        "last_stage": str(last.get("stage") or ""),
        "last_event": str(last.get("event") or ""),
        "last_summary": clip(str(last.get("summary") or ""), 80),
    }


def _percentile(values: list[int], ratio: float) -> int:
    """线性插值的分位数；``values`` 必须已排序。"""
    if not values:
        return 0
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * ratio
    low = int(position)
    high = min(low + 1, len(values) - 1)
    weight = position - low
    return round(values[low] * (1 - weight) + values[high] * weight)


__all__ = [
    "ANSWER_LIMIT",
    "ARGS_LIMIT",
    "BLOCK_LIMIT",
    "DATA_LIMIT",
    "LEVEL_DEBUG",
    "LEVEL_ERROR",
    "LEVEL_INFO",
    "LEVEL_WARN",
    "MESSAGE_LIMIT",
    "MODE_ANSWER",
    "MODE_COMMAND",
    "MODE_JOIN",
    "MODE_SKIP",
    "REASONING_LIMIT",
    "RESULT_LIMIT",
    "STATUS_DEGRADED",
    "STATUS_ERROR",
    "STATUS_OK",
    "STATUS_SKIPPED",
    "SYSTEM_LIMIT",
    "TEXT_LIMIT",
    "TRACE_BYTES",
    "TRACE_LIMIT",
    "ReplyJournal",
    "clip",
    "emit",
    "event",
    "short_urls",
    "summary_of",
]
