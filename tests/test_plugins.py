"""宿主入口、依赖、生命周期和按消息推进的限时会话。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from importlib import metadata
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from stellar.config import PluginConfig, PluginsSection
from stellar.core.contracts import RequestContext
from stellar.core.journal import ReplyJournal
from stellar.plugins import PluginMessage, PluginReply, PluginSpec
from stellar.plugins.runtime import PluginRuntime


def _entry(spec):
    return SimpleNamespace(name=spec.name, load=Mock(return_value=spec))


def _runtime(monkeypatch, channel, *specs, timeout=1, **kwargs):
    entries = [_entry(spec) for spec in specs]
    monkeypatch.setattr(metadata, "entry_points", lambda *, group: entries if group == "stellar.plugins" else [])
    config = PluginsSection(
        enabled=True,
        items={spec.name: PluginConfig(enabled=True) for spec in specs},
        timeout_s=timeout,
    )
    return PluginRuntime(config, channel, **kwargs)


def _msg(text="start", **kwargs):
    return replace(PluginMessage(text, "alice", "group", "room", "main", "1"), **kwargs)


def _ctx(msg):
    return RequestContext(
        text=msg.text,
        user_id=msg.user_id,
        channel=msg.channel,
        channel_id=msg.channel_id,
        account_id=msg.account_id,
        message_id=msg.message_id,
        guild_id=msg.guild_id,
    )


async def _send(runtime, message):
    return await runtime.dispatcher.dispatch(message, _ctx(message))


async def test_only_explicit_entries_load_and_bad_packages_are_isolated(monkeypatch, channel):
    good = _entry(PluginSpec("good", AsyncMock()))
    off = _entry(PluginSpec("off", AsyncMock()))
    other = _entry(PluginSpec("unlisted", AsyncMock()))
    dup = _entry(PluginSpec("duplicate", AsyncMock()))
    broken = SimpleNamespace(name="broken", load=Mock(side_effect=ImportError))
    incompatible = _entry(PluginSpec("future", AsyncMock(), api_version=999))
    scan = Mock(return_value=[good, off, other, dup, dup, incompatible, broken])
    monkeypatch.setattr(metadata, "entry_points", scan)
    cfg = PluginsSection()
    await PluginRuntime(cfg, channel).start()
    cfg.enabled = True
    await PluginRuntime(cfg, channel).start()
    scan.assert_not_called()
    cfg.items = {
        name: PluginConfig(enabled=name != "off")
        for name in ("missing", "off", "duplicate", "future", "broken", "good")
    }
    rt = PluginRuntime(cfg, channel)
    await rt.start()
    await rt.start()
    await rt.enable("off")
    scan.assert_called_once_with(group="stellar.plugins")
    assert rt.active == ("good",)
    assert set(rt.failed) == {"missing", "duplicate", "future", "broken"}
    for entry in (off, other, dup):
        entry.load.assert_not_called()
    good.load.assert_called_once()
    await rt.aclose()


async def test_dependency_order_unload_recovery_and_missing_services(monkeypatch, channel):
    log = []
    obj = object()

    async def apply(ctx):
        log.append(ctx.name)
        ctx.effect(lambda: log.append("-" + ctx.name))
        if ctx.name == "a":
            ctx.provide("first", obj)
        if ctx.name == "b":
            ctx.provide("second", ctx.require("first"))
        if ctx.name == "c":
            assert ctx.require("second") is obj

    rt = _runtime(
        monkeypatch,
        channel,
        PluginSpec("c", apply, ("second",)),
        PluginSpec("b", apply, ("first",)),
        PluginSpec("a", apply),
        PluginSpec("ok", apply),
        PluginSpec("waiting", apply, ("missing",)),
        PluginSpec("sibling", apply, ("first",)),
    )
    await rt.start()
    assert set(rt.active) == {"a", "ok", "b", "sibling", "c"}
    assert log.index("a") < log.index("b") < log.index("c")
    assert rt.waiting == {"waiting": ("missing",)}
    await rt.disable("a")
    assert rt.active == ("ok",)
    assert log.index("-c") < log.index("-b") < log.index("-a")
    assert log.index("-sibling") < log.index("-a")
    assert rt.waiting["b"] == ("first",)
    assert rt.waiting["c"] == ("second",)
    await rt.enable("a")
    assert set(rt.active) == {"a", "ok", "b", "sibling", "c"}
    await rt.aclose()
    await rt.aclose()
    assert log.count("-a") == 2 and log.count("-ok") == 1


async def test_failed_setup_is_atomic_and_effects_run_in_reverse(monkeypatch, channel):
    log, tick = [], AsyncMock()

    async def broken_cleanup():
        log.append("inner")
        raise RuntimeError

    async def setup(ctx):
        ctx.effect(lambda: log.append("outer"))
        ctx.effect(broken_cleanup)
        ctx.command("start", AsyncMock())
        ctx.provide("bad", object())
        ctx.later(0.001, tick)
        ctx.on("x", tick)
        await asyncio.sleep(0.01)
        raise RuntimeError

    async def collision(ctx):
        ctx.provide("existing", "new")

    async def undeclared(ctx):
        ctx.require("existing")

    rt = _runtime(
        monkeypatch,
        channel,
        PluginSpec("bad", setup),
        PluginSpec("needs", AsyncMock(), ("bad",)),
        PluginSpec("other", collision),
        PluginSpec("undeclared", undeclared),
        services={"existing": "original"},
    )
    await rt.start()
    assert set(rt.failed) == {"bad", "other", "undeclared"}
    assert rt.waiting == {"needs": ("bad",)}
    assert log == ["inner", "outer"]
    assert not rt.dispatcher.matches(_msg())
    await rt.emit("x")
    tick.assert_not_awaited()
    await rt.aclose()


async def test_events_and_intervals_are_owned_and_fail_independently(monkeypatch, channel):
    fired, once = asyncio.Event(), asyncio.Event()
    log = []

    async def on_tick():
        log.append("tick")
        fired.set()

    async def setup(ctx):
        ctx.interval(0.005, on_tick)
        ctx.later(0.001, AsyncMock(side_effect=once.set))
        ctx.on("evt", AsyncMock(side_effect=RuntimeError))
        ctx.on("evt", AsyncMock(side_effect=log.append))

    rt = _runtime(monkeypatch, channel, PluginSpec("clock", setup))
    await rt.start()
    await rt.emit("evt", "good")
    await asyncio.wait_for(asyncio.gather(fired.wait(), once.wait()), timeout=1)
    await rt.disable("clock")
    snapshot = list(log)
    await rt.emit("evt", "late")
    await asyncio.sleep(0.02)
    assert log == snapshot and "good" in log
    await rt.aclose()


async def test_scoped_registration_priority_and_read_only_matching(monkeypatch, channel, work_dir):
    calls = []

    async def apply(ctx):
        assert ctx.data_dir == work_dir / ctx.name
        assert ctx.options["list"] == [1]
        ctx.options["list"].append(2)

        async def run(turn):
            calls.append((ctx.name, turn.message.text))
            return PluginReply("ok", images=("https://example.org/img",), local_image=b"pic", voice="wav", at=True)

        ctx.command(re.compile(r"do \d+"), run)

    specs = [PluginSpec("low", apply), PluginSpec("high", apply, priority=10)]
    monkeypatch.setattr(metadata, "entry_points", lambda **kw: [_entry(spec) for spec in specs])
    config = PluginsSection(
        enabled=True,
        dir=str(work_dir),
        items={
            spec.name: PluginConfig(enabled=True, accounts=["main"], groups=["room"], options={"list": [1]})
            for spec in specs
        },
    )
    rt = PluginRuntime(config, channel)
    await rt.start()
    dispatch = rt.dispatcher
    assert config.items["low"].options["list"] == [1]
    msg = _msg("do 10")
    for change in ({"account_id": "other"}, {"channel_id": "else"}, {"channel": "direct"}, {"addressed": False}):
        assert not dispatch.matches(replace(msg, **change))
    assert not dispatch.matches(_msg("do 10 later"))
    assert dispatch.matches(msg) and dispatch.matches(msg) and not calls
    await asyncio.gather(_send(rt, msg), _send(rt, msg))
    assert calls == [("high", "do 10")]
    assert channel.sent == ["ok"] and channel.at_flags == [True]
    assert (
        channel.images == [["https://example.org/img"]] and channel.stickers == [b"pic"] and channel.voices == ["wav"]
    )
    await rt.aclose()


async def test_one_shot_user_wait_then_group_exclusive_and_redelivery(monkeypatch, channel):
    async def answer(turn):
        return turn.message.user_id

    async def choose(turn):
        turn.exclusive(answer, timeout=10)
        return "ready"

    async def start(turn):
        turn.wait_user(choose, timeout=10, match=re.compile("easy|hard"))

    async def setup(ctx):
        ctx.command("start", start)

    rt = _runtime(monkeypatch, channel, PluginSpec("round", setup))
    await rt.start()
    await _send(rt, _msg())
    msg = _msg("easy", addressed=False, message_id="2")
    for change in ({"user_id": "bob"}, {"account_id": "else"}, {"text": "other"}, {"channel_id": "else"}):
        assert not await _send(rt, replace(msg, **change))
    assert await _send(rt, msg)
    bob = _msg("3", addressed=False, message_id="3", user_id="bob")
    assert rt.dispatcher.is_exclusive(_ctx(bob))
    assert not await _send(rt, replace(bob, account_id="other"))
    assert not await _send(rt, replace(bob, channel_id="other"))
    await _send(rt, bob)
    assert not rt.dispatcher.is_exclusive(_ctx(bob))
    assert await _send(rt, bob)
    assert not await _send(rt, replace(bob, message_id="4"))
    assert channel.sent == ["ready", "bob"]
    await rt.aclose()


@pytest.mark.parametrize("fail", ["timeout", "exception", "send"])
async def test_turn_error_releases_ownership_and_never_replies(monkeypatch, channel, fail):
    async def broken(turn):
        turn.exclusive(broken, timeout=1)
        if fail == "timeout":
            await asyncio.Event().wait()
        if fail == "exception":
            raise ValueError("secret detail")
        return "wrong"

    async def start(turn):
        turn.exclusive(broken, timeout=1)

    async def setup(ctx):
        ctx.command("start", start)

    if fail == "send":
        monkeypatch.setattr(channel, "send", AsyncMock(side_effect=OSError))
    journal = ReplyJournal()
    rt = _runtime(monkeypatch, channel, PluginSpec("round", setup), timeout=0.03, journal=journal)
    await rt.start()
    await _send(rt, _msg())
    msg = _msg("bad", message_id="2")
    ctx = _ctx(msg)
    assert await rt.dispatcher.dispatch(msg, ctx)
    assert not channel.sent and not rt.dispatcher.is_exclusive(ctx)
    record = journal.get(ctx.reply_record_id)
    assert record["status"] == "error" and record["trigger"]["reason"] == "round"
    assert "secret detail" not in str(record)
    await rt.aclose()


async def test_overlapping_turns_serialize_per_group_and_unload_cancels_work(monkeypatch, channel):
    entered, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(turn):
        calls.append(turn.message.channel_id)
        if turn.message.channel_id == "other":
            return "other"
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def setup(ctx):
        ctx.command("start", run)

    rt = _runtime(monkeypatch, channel, PluginSpec("p", setup))
    await rt.start()
    task = asyncio.create_task(_send(rt, _msg()))
    await asyncio.wait_for(entered.wait(), 1)
    queued = asyncio.create_task(_send(rt, _msg(message_id="2")))
    assert await _send(rt, _msg(channel_id="other"))
    assert calls == ["room", "other"]
    await rt.disable("p")
    await asyncio.gather(task, queued)
    assert cancelled.is_set() and channel.sent == ["other"]
    await rt.aclose()


async def test_dependency_ready_order_does_not_decide_command_priority(monkeypatch, channel):
    async def setup(ctx):
        ctx.command("start", AsyncMock(return_value=ctx.name))
        if ctx.name == "later":
            ctx.provide("ready", True)

    rt = _runtime(
        monkeypatch,
        channel,
        PluginSpec("first", setup, ("ready",)),
        PluginSpec("later", setup),
        PluginSpec("x", setup, ("y",)),
        PluginSpec("y", setup, ("x",)),
    )
    await rt.start()
    assert rt.waiting == {"x": ("y",), "y": ("x",)}
    await _send(rt, _msg())
    assert channel.sent == ["first"]
    await rt.aclose()


async def test_address_name_survives_as_answer_and_session_timeout_respects_mute(monkeypatch, channel):
    received, expired = [], asyncio.Event()
    muted = False

    async def expire():
        expired.set()
        return "late"

    async def on_round(turn):
        received.append(turn.message.text)
        turn.exclusive(on_round, timeout=0.03, on_timeout=expire)

    async def setup(ctx):
        ctx.command("start", on_round)

    rt = _runtime(monkeypatch, channel, PluginSpec("round", setup), can_reply=lambda ctx: not muted)
    await rt.start()
    await _send(rt, _msg())
    await _send(rt, _msg("", original="阿米娅", message_id="2"))
    muted = True
    await asyncio.wait_for(expired.wait(), 1)
    assert received == ["start", "阿米娅"]
    assert not channel.sent and not rt.dispatcher.is_exclusive(_ctx(_msg()))
    await rt.aclose()
