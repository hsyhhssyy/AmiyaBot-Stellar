"""Append-only API billing ledger; historical charges are never recalculated."""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)
BILLING_TZ = timezone(timedelta(hours=8))
_ZERO = Decimal(0)
_SCOPE: ContextVar[tuple[str, str, str, str]] = ContextVar("billing_scope", default=("public", "", "system", ""))
_FIELDS = ("cache_hit", "cache_miss", "output")
_DEEPSEEK = {
    "deepseek-flash": ("0.04", "2", "8"),
    "deepseek-v4-flash": ("0.04", "2", "8"),
    "deepseek-v4-flash-vision-exp": ("0.04", "2", "8"),
    "deepseek-v4-pro": ("0.30", "9", "27"),
}
# Dates are tariff inputs, not process metadata. Weekend make-up days remain off-peak.
_HOLIDAYS = (
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
    ("2027-01-01", "2027-01-03"),
    ("2027-02-05", "2027-02-13"),
    ("2027-04-03", "2027-04-05"),
    ("2027-05-01", "2027-05-05"),
    ("2027-06-09", "2027-06-09"),
    ("2027-09-15", "2027-09-15"),
    ("2027-10-01", "2027-10-07"),
)
_OFFICIAL_HOURS = "09:00-12:00,14:00-18:00"
_GROUPINGS = {
    "detail": (),
    "day": ("day",),
    "key": ("day", "key_id"),
    "scope": ("day", "channel", "channel_id"),
    "key_scope": ("day", "key_id", "channel", "channel_id"),
}
_FILTERS = ("key_id", "channel", "channel_id", "provider", "model", "purpose", "status", "billing_status")


def money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount
    except (InvalidOperation, ValueError, TypeError):
        pass
    return _ZERO


def day_of(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, BILLING_TZ).date().isoformat()


def scope_now() -> tuple[str, str, str, str]:
    return _SCOPE.get()


@contextmanager
def billing_scope(channel: str, channel_id: str, purpose: str, profile: str = "") -> Iterator[None]:
    token = _SCOPE.set((channel, str(channel_id or ""), purpose, profile))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def session_scope(session_key: str) -> tuple[str, str]:
    parts = session_key.split(":")
    if len(parts) >= 2 and parts[0] in {"group", "ambient"} and parts[1]:
        return "group", parts[1]
    if len(parts) == 2 and parts[0] == "direct" and parts[1] not in {"", "unknown"}:
        return "direct", parts[1]
    if len(parts) >= 3 and parts[0] == "channel" and parts[1] and parts[2]:
        return "channel", f"{parts[1]}:{parts[2]}"
    return "public", ""


def endpoint_host(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


def key_identity(key: str, endpoint: str) -> tuple[str, str]:
    host = endpoint_host(endpoint)
    digest = hashlib.sha256(f"{host}\0{key}".encode()).hexdigest()
    suffix = key[-4:] if len(key) >= 8 else ""
    return digest, f"{host or 'local'} · {('****' + suffix + ' · ') if suffix else ''}{digest[:8]}"


def valid_schedule(hours: str, days: str) -> bool:
    try:
        if days and any(part.strip() not in "1234567" or len(part.strip()) != 1 for part in days.split(",")):
            return False
        if hours:
            for part in hours.split(","):
                left, right = (value.strip() for value in part.split("-"))
                start, end = _minutes(left), _minutes(right)
                if start == end or start == 1440 or end == 0:
                    return False
        return True
    except (ValueError, TypeError):
        return False


def _minutes(value: str) -> int:
    if len(value) != 5 or value[2] != ":":
        raise ValueError("invalid time")
    hour, minute = int(value[:2]), int(value[3:])
    if not (0 <= hour <= 24 and 0 <= minute < 60 and (hour != 24 or minute == 0)):
        raise ValueError("invalid time")
    return hour * 60 + minute


def _peak(timestamp: float, hours: str, days: str, official: bool) -> bool:
    now = datetime.fromtimestamp(timestamp, BILLING_TZ)
    if official and any(start <= now.date().isoformat() <= end for start, end in _HOLIDAYS):
        return False
    weekdays = {int(value.strip()) for value in (days or "1,2,3,4,5,6,7").split(",")}
    if not hours:
        return now.isoweekday() in weekdays
    minute = now.hour * 60 + now.minute
    yesterday = 7 if now.isoweekday() == 1 else now.isoweekday() - 1
    for period in hours.split(","):
        left, right = (_minutes(value.strip()) for value in period.split("-"))
        if left < right:
            if now.isoweekday() in weekdays and left <= minute < right:
                return True
        elif (now.isoweekday() in weekdays and minute >= left) or (yesterday in weekdays and minute < right):
            return True
    return False


def model_price(provider: str, endpoint: str, model: str, config: Mapping[str, Any], timestamp: float) -> dict:
    is_deepseek = endpoint_host(endpoint) == "api.deepseek.com"
    official = _DEEPSEEK.get(model) if is_deepseek else None
    hours = str(config.get("billing_peak_hours") or "")
    days = str(config.get("billing_peak_days") or "")
    custom_schedule = bool(hours or days)
    peak = _peak(
        timestamp,
        hours or (_OFFICIAL_HOURS if official else ""),
        days or ("1,2,3,4,5" if official else ""),
        bool(official and not custom_schedule),
    )
    prices: dict[str, Any] = {
        "currency": "CNY", "unit": "million_tokens", "period": "peak" if peak else "offpeak",
    }
    sources: set[str] = set()
    for index, field in enumerate(_FIELDS):
        explicit = config.get(f"billing_{field}")
        discounted = config.get(f"billing_offpeak_{field}")
        if not peak and discounted is not None:
            value, source = money(discounted), "manual"
        elif explicit is not None:
            value, source = money(explicit), "manual"
        elif official:
            value, source = money(official[index]) / (1 if peak else 2), "deepseek"
        else:
            value, source = _ZERO, "unpriced"
        prices[field] = str(value)
        sources.add(source)
    prices["source"] = "+".join(sorted(sources))
    return prices


def json_usage(data: Mapping[str, Any], *, gemini: bool = False, protocol: str = "") -> dict[str, Any]:
    effective = "gemini" if gemini else (protocol or "openai")
    raw = data.get("usageMetadata" if effective == "gemini" else "usage") or {}
    if not isinstance(raw, dict):
        return {}
    if effective == "gemini":
        usage = {}
        for key, target in (
            ("promptTokenCount", "prompt_tokens"), ("candidatesTokenCount", "completion_tokens"),
            ("totalTokenCount", "total_tokens"), ("cachedContentTokenCount", "cache_hit_tokens"),
            ("thoughtsTokenCount", "reasoning_tokens"),
        ):
            if isinstance(raw.get(key), int):
                usage[target] = raw[key]
        if "reasoning_tokens" in usage:
            usage["completion_tokens"] = usage.get("completion_tokens", 0) + usage["reasoning_tokens"]
        return usage
    if effective == "anthropic":
        usage = {}
        inp = raw.get("input_tokens") if isinstance(raw.get("input_tokens"), int) else 0
        out = raw.get("output_tokens") if isinstance(raw.get("output_tokens"), int) else None
        cache_read = raw.get("cache_read_input_tokens") if isinstance(raw.get("cache_read_input_tokens"), int) else None
        cache_create = (
            raw.get("cache_creation_input_tokens") if isinstance(raw.get("cache_creation_input_tokens"), int) else 0
        )
        if any(
            isinstance(raw.get(k), int)
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        ):
            prompt_tokens = inp + (cache_read or 0) + cache_create
            usage["prompt_tokens"] = prompt_tokens
            if cache_read is not None:
                usage["cache_hit_tokens"] = cache_read
                usage["cache_miss_tokens"] = max(0, prompt_tokens - cache_read)
        if out is not None:
            usage["completion_tokens"] = out
        if "prompt_tokens" in usage and "completion_tokens" in usage:
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        return usage
    if effective == "responses":
        usage = {}
        if isinstance(raw.get("input_tokens"), int):
            usage["prompt_tokens"] = raw["input_tokens"]
        if isinstance(raw.get("output_tokens"), int):
            usage["completion_tokens"] = raw["output_tokens"]
        if isinstance(raw.get("total_tokens"), int):
            usage["total_tokens"] = raw["total_tokens"]
        in_details = raw.get("input_tokens_details")
        if isinstance(in_details, dict) and isinstance(in_details.get("cached_tokens"), int):
            hit = in_details["cached_tokens"]
            usage["cache_hit_tokens"] = hit
            if "prompt_tokens" in usage:
                usage["cache_miss_tokens"] = max(0, usage["prompt_tokens"] - hit)
        out_details = raw.get("output_tokens_details")
        if isinstance(out_details, dict) and isinstance(out_details.get("reasoning_tokens"), int):
            usage["reasoning_tokens"] = out_details["reasoning_tokens"]
        return usage
    usage = dict(raw)
    details = raw.get("prompt_tokens_details")
    usage["cache_hit_tokens"] = raw.get(
        "prompt_cache_hit_tokens", details.get("cached_tokens", 0) if isinstance(details, dict) else 0,
    )
    if "prompt_cache_miss_tokens" in raw:
        usage["cache_miss_tokens"] = raw["prompt_cache_miss_tokens"]
    return usage


def unit_price(provider: str, endpoint: str, purpose: str, manual: Any = None) -> dict:
    if purpose == "tts":
        official = provider == "deepseek" and endpoint_host(endpoint) == "api.deepseek.com"
        rate = money(manual) if manual is not None else Decimal("1.5") if official else _ZERO
        return {
            "currency": "CNY", "unit": "10000_chars", "rate": str(rate),
            "source": "manual" if manual is not None else "deepseek" if official else "unpriced",
        }
    official = provider == "deepseek" and endpoint_host(endpoint) == "api.deepseek.com"
    return {
        "currency": "CNY", "unit": "request", "rate": "0.005" if official else "0",
        "source": "deepseek" if official else "unpriced",
    }


class BillingStore:
    """Daily JSONL files, independent of the bounded reply journal."""

    def __init__(self, directory: str | Path = "data/billing") -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._writer_lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._writer: threading.Thread | None = None
        self._closed = False

    def _ensure_writer(self) -> None:
        if self._writer is None and not self._closed:
            self._writer = threading.Thread(target=self._write_loop, name="stellar-billing", daemon=True)
            self._writer.start()

    def _write_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                day, line = item
                self._write_line(day, line)
            finally:
                self._queue.task_done()

    def _write_line(self, day: str, line: str) -> None:
        try:
            with self._lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                with (self.directory / f"{day}.jsonl").open("ab+") as stream:
                    if stream.seek(0, 2):
                        stream.seek(-1, 2)
                        if stream.read(1) != b"\n":
                            stream.write(b"\n")
                    stream.write(line.encode("utf-8"))
        except OSError:
            _LOG.exception("billing append failed")

    def append(self, record: dict[str, Any]) -> None:
        try:
            day = str(record["day"])
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        except (KeyError, TypeError, ValueError):
            _LOG.exception("billing append failed")
            return
        with self._writer_lock:
            if self._closed:
                self._write_line(day, line)
                return
            self._ensure_writer()
            self._queue.put((day, line))

    def flush(self) -> None:
        """等待后台队列中尚未落盘的账单条目写完。"""
        self._queue.join()

    def close(self) -> None:
        """停止后台写线程并冲刷全部已入队账单。"""
        with self._writer_lock:
            if self._closed:
                return
            self._closed = True
            writer = self._writer
            self._writer = None
            if writer is not None:
                self._queue.put(None)
        if writer is not None:
            writer.join(timeout=2.0)

    def rows(self, start: str = "", end: str = "") -> Iterator[dict[str, Any]]:
        self.flush()
        if start:
            start = date.fromisoformat(start).isoformat()
        if end:
            end = date.fromisoformat(end).isoformat()
        if start and end and start > end:
            raise ValueError("开始日期晚于结束日期")
        for path in sorted(self.directory.glob("????-??-??.jsonl"), reverse=True):
            if (start and path.stem < start) or (end and path.stem > end):
                continue
            try:
                with path.open(encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("day") == path.stem:
                            yield row
            except OSError:
                _LOG.warning("billing read failed")

    def query(
        self,
        *,
        start: str = "",
        end: str = "",
        group_by: str = "key_scope",
        filters: Mapping[str, str] | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        if group_by not in _GROUPINGS:
            raise ValueError("无效聚合方式")
        filters = filters or {}
        dimensions = _GROUPINGS[group_by]
        groups: dict[tuple, dict[str, Any]] = {}
        details = []
        options: dict[str, set[str]] = {key: set() for key in _FILTERS}
        group_ids: set[str] = set()
        keys: dict[str, str] = {}
        total_cost, requests, unknown, unpriced = _ZERO, 0, 0, 0
        for row in self.rows(start, end):
            for key in _FILTERS:
                value = str(row.get(key, ""))
                if value:
                    options[key].add(value)
            group_id = row.get("channel_id")
            if row.get("channel") == "group" and group_id:
                group_ids.add(str(group_id))
            if row.get("key_id"):
                keys[row["key_id"]] = row.get("key_label", "")
            if any(value and row.get(key) != value for key, value in filters.items() if key in _FILTERS):
                continue
            cost = money(row.get("cost"))
            total_cost += cost
            requests += 1
            is_unknown = row.get("billing_status") == "unknown"
            is_unpriced = row.get("billing_status") == "unpriced"
            unknown += is_unknown
            unpriced += is_unpriced
            if not dimensions:
                details.append(row)
                continue
            key = tuple(row.get(field, "") for field in dimensions)
            item = groups.setdefault(key, {
                **dict(zip(dimensions, key, strict=True)),
                "cost": _ZERO, "requests": 0, "unknown": 0, "unpriced": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_hit_tokens": 0,
            })
            if "key_id" in dimensions:
                item["key_label"] = row.get("key_label", "")
            item["cost"] += cost
            item["requests"] += 1
            item["unknown"] += is_unknown
            item["unpriced"] += is_unpriced
            usage = row.get("usage") or {}
            for field, source in (
                ("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
                ("cache_hit_tokens", "cache_hit_tokens"),
            ):
                item[field] += int(usage.get(source) or 0)
        if dimensions:
            details = sorted(groups.values(), key=lambda row: (row["day"], row["cost"]), reverse=True)
            for item in details:
                item["cost"] = str(item["cost"])
        else:
            details.sort(key=lambda row: row.get("timestamp", 0), reverse=True)
        return {
            "ok": True, "items": details[offset:offset + limit], "total": len(details),
            "cost": str(total_cost), "requests": requests, "unknown": unknown, "unpriced": unpriced,
            "options": {key: sorted(values) for key, values in options.items()}, "keys": keys,
            "group_ids": sorted(group_ids),
        }

    def scope_total(self, channel: str, channel_id: str, start: str, end: str) -> str:
        return str(sum(
            (money(row.get("cost")) for row in self.rows(start, end)
             if row.get("channel") == channel and row.get("channel_id") == channel_id),
            _ZERO,
        ))


class BillingMeter:
    """An immutable client identity and pricing configuration."""

    def __init__(
        self,
        store: BillingStore | None,
        provider: str,
        key: str,
        endpoint: str,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.provider = provider
        self.host = endpoint_host(endpoint)
        self.key_id, self.key_label = key_identity(key, endpoint)
        self.config = dict(config or {})
        self._endpoint = endpoint

    def attempt(
        self,
        model: str,
        attempt: int = 1,
        *,
        purpose: str = "",
        vision: bool = False,
        unit: bool = False,
    ) -> BillingAttempt:
        timestamp = time.time()
        channel, channel_id, default_purpose, profile = scope_now()
        purpose = purpose or default_purpose
        if vision and purpose == "answer":
            purpose = "vision"
        price = (
            unit_price(self.provider, self._endpoint, purpose, self.config.get("billing_per_10k_chars"))
            if unit else model_price(self.provider, self._endpoint, model, self.config, timestamp)
        )
        return BillingAttempt(self.store, {
            "timestamp": timestamp, "day": day_of(timestamp), "key_id": self.key_id,
            "key_label": self.key_label, "provider": self.provider, "endpoint": self.host,
            "channel": channel, "channel_id": channel_id, "purpose": purpose, "profile": profile,
            "model": model, "attempt": attempt, "vision": vision, "pricing": price,
        })


class BillingAttempt:
    """Record once even on cancellation, timeout, or invalid responses."""

    def __init__(self, store: BillingStore | None, row: dict[str, Any]) -> None:
        self._store = store
        self._row = row
        self._started = time.monotonic()
        self._finished = False

    def __enter__(self) -> BillingAttempt:
        return self

    def __exit__(self, *_: Any) -> None:
        if not self._finished:
            self.finish(status="unknown")

    def finish(
        self, *, usage: Mapping[str, Any] | None = None, status: str = "success",
        quantity: int | None = None, upstream_cost: Any = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        if self._store is None:
            return
        price = self._row["pricing"]
        usage = {
            key: value for key, value in (usage or {}).items()
            if key in ("prompt_tokens", "completion_tokens", "total_tokens", "cache_hit_tokens",
                       "cache_miss_tokens", "reasoning_tokens", "characters")
            and isinstance(value, int) and not isinstance(value, bool) and value >= 0
        }
        cost = _ZERO
        billing_status = "known"
        if upstream_cost is not None:
            cost = money(upstream_cost)
            price = {**price, "source": "upstream", "reported_cost": str(cost)}
        elif status == "rejected":
            pass
        elif status != "success":
            billing_status = "unknown"
        elif price["unit"] == "million_tokens":
            if "completion_tokens" not in usage or not ("prompt_tokens" in usage or "cache_miss_tokens" in usage):
                billing_status = "unknown"
            else:
                hit = usage.get("cache_hit_tokens", 0)
                miss = usage.get("cache_miss_tokens", max(0, usage.get("prompt_tokens", 0) - hit))
                cost = (hit * money(price["cache_hit"]) + miss * money(price["cache_miss"])
                        + usage["completion_tokens"] * money(price["output"])) / 1_000_000
        elif quantity is None:
            billing_status = "unknown"
        else:
            cost = max(0, quantity) * money(price["rate"]) / (10_000 if price["unit"] == "10000_chars" else 1)
        if billing_status == "known" and status == "success" and price.get("source") == "unpriced":
            billing_status = "unpriced"
        self._store.append({
            **self._row, "pricing": price, "usage": usage, "quantity": quantity,
            "cost": str(cost), "status": status, "billing_status": billing_status,
            "latency_ms": int((time.monotonic() - self._started) * 1000),
        })
