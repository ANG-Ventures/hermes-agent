"""Spooled restart follow-ups must survive the REAL GatewayRunner.start() path.

Argus r1 (t_e253d9d5): start() loaded the spool into ``_startup_restore_queue``
and then rebound that list to ``[]`` one statement later, so every follow-up
spooled while draining was deleted from disk AND dropped (lost=4/4). The unit
test called ``_load_restart_followups()`` directly and never saw it.

Oracle is independent of the production loader: the fake adapter's
``handle_message`` receipts plus the spool dir on disk.
"""

import asyncio

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.run import GatewayRunner
from gateway.session import SessionSource


class _RecordingAdapter(BasePlatformAdapter):
    def __init__(self, platform, received):
        super().__init__(PlatformConfig(enabled=True, token="t"), platform)
        self._received = received

    async def connect(self, *, is_reconnect: bool = False):
        if hasattr(self, "_mark_connected"):
            self._mark_connected()
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id="1")

    async def send_typing(self, chat_id, metadata=None):
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}

    async def handle_message(self, event):
        self._received.append((event.source.chat_id, event.text))


@pytest.mark.asyncio
async def test_spooled_followups_reach_handle_message_through_real_start(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()

    # previous life: 4 follow-ups spooled while draining (incident shape)
    expected = []
    for i in range(4):
        src = SessionSource(
            platform=Platform.TELEGRAM, chat_id=str(100 + i), chat_type="dm", user_id="u1"
        )
        assert rf.spool_followup(f"agent:main:telegram:dm:{100 + i}", f"follow-up {i}", src.to_dict())
        expected.append((str(100 + i), f"follow-up {i}"))

    # next life: real start()
    received: list = []
    runner = GatewayRunner(
        GatewayConfig(
            platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")},
            sessions_dir=tmp_path / "sessions",
        )
    )
    runner._create_adapter = lambda platform, cfg: _RecordingAdapter(platform, received)

    async def _no_secondary():
        return 0

    runner._start_secondary_profile_adapters = _no_secondary

    try:
        await asyncio.wait_for(runner.start(), timeout=60)
        for _ in range(100):
            if len(received) >= len(expected) and not list(rf.spool_dir().glob("*.json")):
                break
            await asyncio.sleep(0.1)
    finally:
        try:
            await asyncio.wait_for(runner.stop(), timeout=30)
        except Exception:
            pass

    assert received == expected, f"delivered {received!r}, spool now {list(rf.spool_dir().glob('*'))!r}"
    assert list(rf.spool_dir().glob("*.json")) == []


@pytest.mark.asyncio
async def test_failed_start_keeps_followups_for_next_boot(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="101", chat_type="dm", user_id="u1")
    assert rf.spool_followup("agent:main:telegram:dm:101", "retry me", source.to_dict())

    def runner():
        result = GatewayRunner(GatewayConfig(
            platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")},
            sessions_dir=tmp_path / "sessions",
        ))
        async def _no_secondary():
            return 0
        result._start_secondary_profile_adapters = _no_secondary
        return result

    first = runner()
    def unavailable(*args):
        raise RuntimeError("adapter unavailable")
    first._create_adapter = unavailable
    with pytest.raises(RuntimeError, match="adapter unavailable"):
        await first.start()
    assert len(list(rf.spool_dir().glob("*.json"))) == 1
    del first

    received = []
    second = runner()
    second._create_adapter = lambda platform, cfg: _RecordingAdapter(platform, received)
    try:
        await asyncio.wait_for(second.start(), timeout=60)
        for _ in range(100):
            if received and not list(rf.spool_dir().glob("*.json")):
                break
            await asyncio.sleep(0.1)
        assert received == [("101", "retry me")]
        assert list(rf.spool_dir().glob("*.json")) == []
    finally:
        await asyncio.wait_for(second.stop(), timeout=30)


@pytest.mark.asyncio
async def test_interrupted_replay_only_retries_unaccepted_followup(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()
    for i in (1, 2):
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=str(i), chat_type="dm", user_id="u1")
        assert rf.spool_followup(f"agent:main:telegram:dm:{i}", f"item {i}", source.to_dict())

    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    runner._startup_restore_queue = []
    await runner._load_restart_followups()
    accepted = []
    entered = asyncio.Event()
    class PartialAdapter:
        async def handle_message(self, event):
            if event.text == "item 2":
                entered.set()
                await asyncio.Future()
            accepted.append(event.text)
    runner._adapter_for_source = lambda source: PartialAdapter()
    task = asyncio.create_task(runner._drain_startup_restore_queue())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert accepted == ["item 1"]
    assert [r["text"] for r in rf.take_followups()[0]] == ["item 2"]


# ── boot replay: idempotent and ordered (PR #969) ─────────────────────────────


def _spool_event(platform, chat_id, message_id, when, text="", media=(), message_type=None, now=None):
    """Write one version-2 record the way ``_preserve_followup_across_restart`` does."""
    from datetime import datetime, timezone

    from gateway.platforms.base import MessageEvent, MessageType

    src = SessionSource(platform=platform, chat_id=chat_id, chat_type="dm", user_id="u1")
    kind = message_type or (MessageType.VOICE if media else MessageType.TEXT)
    event = MessageEvent(text=text, message_type=kind, source=src, message_id=message_id,
                         media_urls=list(media), media_types=["audio/ogg"] * len(media),
                         timestamp=datetime.fromtimestamp(when, timezone.utc))
    fields, bad = rf.event_fields(event)
    assert bad is None, bad
    path = rf.spool_followup(f"agent:main:{platform.value}:dm:{chat_id}", text, src.to_dict(),
                             event=fields, now=now)
    assert path is not None
    return path


async def _replayed(runner):
    """Real boot loader + startup-restore drain; returns the accepted events in order."""
    accepted = []

    class _Recorder:
        async def handle_message(self, event):
            accepted.append(event)

    runner._startup_restore_queue = []
    runner._adapter_for_source = lambda source: _Recorder()
    await runner._load_restart_followups()
    await runner._drain_startup_restore_queue()
    return accepted


@pytest.mark.asyncio
async def test_telegram_boot_replay_dedupes_and_orders_by_message_time(tmp_path, monkeypatch, caplog):
    """At-least-once writers: the same message written twice, a later note carrying an earlier
    one's audio merged in, and records written out of message order. Boot replays each message
    once, each audio once, in message order."""
    import logging

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()
    t0 = 1_900_000_000.0
    # File order (write time): B+A first (teardown sink), then A twice (early sweep, late sweep).
    _spool_event(Platform.TELEGRAM, "7", "11", t0 + 1, media=["/c/b.oga", "/c/a.oga"], now=t0 + 10)
    _spool_event(Platform.TELEGRAM, "7", "10", t0, media=["/c/a.oga"], now=t0 + 11)
    _spool_event(Platform.TELEGRAM, "7", "10", t0, media=["/c/a.oga"], now=t0 + 12)
    # Text follow-up C written first of all, but sent last.
    _spool_event(Platform.TELEGRAM, "7", "12", t0 + 2, text="follow-up C", now=t0 + 5)
    # A note whose audio was all replayed already, and no text: acknowledged, not replayed.
    _spool_event(Platform.TELEGRAM, "7", "13", t0 + 3, media=["/c/a.oga"], now=t0 + 13)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    with caplog.at_level(logging.INFO, logger="gateway.fork_ext.restart_followups"):
        accepted = await _replayed(runner)
    assert [(e.message_id, list(e.media_urls), e.text) for e in accepted] == [
        ("10", ["/c/a.oga"], ""),
        ("11", ["/c/b.oga"], ""),
        ("12", [], "follow-up C"),
    ]
    assert list(rf.spool_dir().glob("*.json")) == []
    drops = [r.getMessage() for r in caplog.records if "PHASE=restart_followup_" in r.getMessage()]
    assert sum("message_id=10" in m and "duplicate" in m for m in drops) == 1, drops
    assert sum("message_id=13" in m for m in drops) >= 1, drops
    assert all("chat=7" in m for m in drops), drops


@pytest.mark.asyncio
async def test_non_telegram_and_id_less_records_replay_exactly_as_main(tmp_path, monkeypatch):
    """Control: records of other platforms, and Telegram records without a message id, keep file
    order and are never merged or dropped, even when their message times are out of order or
    their ids repeat (main replays every record in file order)."""
    from gateway.platforms.base import MessageType

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()
    t0 = 1_900_000_000.0
    _spool_event(Platform.DISCORD, "55", "900", t0 + 5, text="discord later msg", now=t0 + 1)
    _spool_event(Platform.DISCORD, "55", "800", t0, text="discord earlier msg", now=t0 + 2)
    _spool_event(Platform.DISCORD, "55", "800", t0, text="discord earlier msg", now=t0 + 3)
    _spool_event(Platform.DISCORD, "55", "801", t0 + 1, text="", media=["/c/d.ogg"],
                 message_type=MessageType.VOICE, now=t0 + 4)
    _spool_event(Platform.DISCORD, "55", "802", t0 + 2, text="", media=["/c/d.ogg"],
                 message_type=MessageType.VOICE, now=t0 + 5)
    _spool_event(Platform.TELEGRAM, "8", None, t0 + 9, text="telegram id-less one", now=t0 + 6)
    _spool_event(Platform.TELEGRAM, "8", None, t0, text="telegram id-less two", now=t0 + 7)
    src = SessionSource(platform=Platform.TELEGRAM, chat_id="8", chat_type="dm", user_id="u1")
    assert rf.spool_followup("agent:main:telegram:dm:8", "telegram v1 text", src.to_dict(), now=t0 + 8)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    accepted = await _replayed(runner)
    assert [(e.source.chat_id, e.message_id, e.text, list(e.media_urls)) for e in accepted] == [
        ("55", "900", "discord later msg", []),
        ("55", "800", "discord earlier msg", []),
        ("55", "800", "discord earlier msg", []),
        ("55", "801", "", ["/c/d.ogg"]),
        ("55", "802", "", ["/c/d.ogg"]),
        ("8", None, "telegram id-less one", []),
        ("8", None, "telegram id-less two", []),
        ("8", None, "telegram v1 text", []),
    ]
    assert list(rf.spool_dir().glob("*.json")) == []



@pytest.mark.asyncio
async def test_same_message_written_twice_keeps_the_later_merged_write(tmp_path, monkeypatch):
    """A text follow-up merged into a parked note after its first write: the second write of the
    same message carries the follow-up, and boot replays that one."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()
    t0 = 1_900_000_000.0
    _spool_event(Platform.TELEGRAM, "7", "20", t0, media=["/c/a.oga"], now=t0 + 10)
    _spool_event(Platform.TELEGRAM, "7", "20", t0, text="and the follow-up", media=["/c/a.oga"],
                 now=t0 + 11)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    accepted = await _replayed(runner)
    assert [(e.message_id, list(e.media_urls), e.text) for e in accepted] == [
        ("20", ["/c/a.oga"], "and the follow-up"),
    ]
    assert list(rf.spool_dir().glob("*.json")) == []
