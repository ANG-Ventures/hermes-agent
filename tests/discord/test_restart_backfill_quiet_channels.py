"""Restart backfill for channels that were QUIET before the restart.

The reconnect sweep picked channels by "last bot activity within the lookback
(900 s)". A channel whose last activity was 31 min before the restart was never
scanned, so a message sent into it during the restart (seconds old) was lost.

These tests pin the bounded fix: a known channel quiet past the lookback is
scanned only when the client cache says it has a message newer than the scan
anchor (no REST call, no history scan otherwise), and only when the channel
gates admit it. All fixtures are synthetic.
"""
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests.discord.test_restart_backfill import (
    _FakeAuthor,
    _build_adapter_with_store,
    _make_msg,
    _seed_session_for_channel,
)

_DISCORD_EPOCH_MS = 1420070400000


def _snowflake_at(epoch_s: float, seq: int = 0) -> int:
    return ((int(epoch_s * 1000) - _DISCORD_EPOCH_MS) << 22) + seq


class _TimedChannel:
    """Channel double whose history() honours ``after`` and exposes the
    cache-only ``last_message_id`` a fresh gateway connect provides."""

    def __init__(self, channel_id, messages=(), name="quiet", guild_id=44444):
        self.id = channel_id
        self.name = name
        self.guild = SimpleNamespace(id=guild_id, name="srv")
        self._messages = list(messages)
        self.history_calls = []

    @property
    def last_message_id(self):
        return max((m.id for m in self._messages), default=None)

    def history(self, *, after=None, oldest_first=True, limit=50):
        self.history_calls.append({"after": after, "limit": limit})
        floor = getattr(after, "id", 0) if after is not None else 0
        msgs = sorted((m for m in self._messages if m.id > floor), key=lambda m: m.id)
        if not oldest_first:
            msgs.reverse()
        msgs = msgs[:limit]

        async def _gen():
            for m in msgs:
                yield m
        return _gen()


def _wire_client(adapter, channels, bot=None):
    by_id = {int(c.id): c for c in channels}
    adapter._client = SimpleNamespace(
        user=bot or _FakeAuthor(99999, "bot", bot=True),
        get_channel=lambda _id: by_id.get(int(_id)),
        fetch_channel=AsyncMock(side_effect=AssertionError("quiet path must not REST-fetch")),
    )


def _restart_now(adapter, now):
    """Graceful shutdown 60 s before ``now`` (a normal restart)."""
    adapter._restart_recovery.flush(shutdown_ts=now - 60)


@pytest.fixture()
def _tmp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.asyncio
async def test_quiet_channel_message_sent_during_restart_is_recovered(_tmp_home):
    """The incident shape: last activity 31 min ago, message seconds old."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981001)
    _seed_session_for_channel(adapter, store, db, channel, author)
    channel._messages = [_make_msg(_snowflake_at(now - 5), author, channel, content="are you back?")]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert [m.content for m in adapter._dispatched] == ["are you back?"]


@pytest.mark.asyncio
async def test_quiet_thread_message_sent_during_restart_is_recovered(_tmp_home):
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    author = _FakeAuthor(11111)
    thread = _TimedChannel(981002, name="a-thread")
    thread.parent_id = 981099
    thread._messages = [_make_msg(_snowflake_at(now - 3), author, thread, content="in thread")]
    adapter._restart_recovery.mark_channel_active(str(thread.id), now=now - 2 * 3600)
    _restart_now(adapter, now)
    _wire_client(adapter, [thread])

    await adapter._backfill_missed_messages()
    assert [m.content for m in adapter._dispatched] == ["in thread"]


@pytest.mark.asyncio
async def test_quiet_channel_without_new_message_is_not_scanned(_tmp_home):
    """Bounded: a quiet channel whose cached last message predates the anchor
    costs no history call at all."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981003)
    channel._messages = [_make_msg(_snowflake_at(now - 40 * 60), author, channel, content="old")]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 40 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert channel.history_calls == []
    assert adapter._dispatched == []


@pytest.mark.asyncio
async def test_quiet_channel_old_unrelated_history_excluded(_tmp_home):
    """Only messages after the anchor are recovered; older history in the same
    quiet channel (already answered or unrelated) is never re-injected."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981004)
    _seed_session_for_channel(adapter, store, db, channel, author)
    channel._messages = [
        _make_msg(_snowflake_at(now - 3 * 3600), author, channel, content="three hours old"),
        _make_msg(_snowflake_at(now - 31 * 60), author, channel, content="31 min old"),
        _make_msg(_snowflake_at(now - 4), author, channel, content="new"),
    ]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert [m.content for m in adapter._dispatched] == ["new"]


@pytest.mark.asyncio
async def test_quiet_channel_not_in_allowlist_gets_zero(_tmp_home, monkeypatch):
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    monkeypatch.setenv("DISCORD_ALLOWED_CHANNELS", "981999")
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981005)
    channel._messages = [_make_msg(_snowflake_at(now - 5), author, channel)]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert channel.history_calls == [], "an unauthorized channel's history must not be read"
    assert adapter._dispatched == []


@pytest.mark.asyncio
async def test_quiet_channel_ignored_gets_zero(_tmp_home, monkeypatch):
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    monkeypatch.setenv("DISCORD_IGNORED_CHANNELS", "981006")
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981006)
    channel._messages = [_make_msg(_snowflake_at(now - 5), author, channel)]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert channel.history_calls == []
    assert adapter._dispatched == []


@pytest.mark.asyncio
async def test_quiet_channel_held_message_gets_zero(_tmp_home):
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981007)
    _seed_session_for_channel(adapter, store, db, channel, author)
    held_id = _snowflake_at(now - 5)
    channel._messages = [_make_msg(held_id, author, channel, content="/queue x")]
    adapter.mark_platform_message_held(str(held_id))
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    await adapter._backfill_missed_messages()
    assert adapter._dispatched == []


@pytest.mark.asyncio
async def test_quiet_channels_respect_aggregate_cap_recent_first(_tmp_home, monkeypatch):
    """Quiet candidates share the existing max_channels cap; recently-active
    channels keep priority, quiet ones fill the remainder newest-first."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    monkeypatch.setenv("DISCORD_RESTART_BACKFILL_MAX_CHANNELS", "2")
    now = time.time()
    author = _FakeAuthor(11111)
    recent = _TimedChannel(981010)
    recent._messages = [_make_msg(_snowflake_at(now - 1), author, recent, content="recent")]
    adapter._restart_recovery.mark_channel_active(str(recent.id), now=now - 30)
    quiet = []
    for i in range(4):
        ch = _TimedChannel(981020 + i)
        ch._messages = [_make_msg(_snowflake_at(now - 50 + i), author, ch, content=f"q{i}")]
        adapter._restart_recovery.mark_channel_active(str(ch.id), now=now - 3600)
        quiet.append(ch)
    _restart_now(adapter, now)
    _wire_client(adapter, [recent, *quiet])

    await adapter._backfill_missed_messages()
    assert [m.content for m in adapter._dispatched] == ["recent", "q3"]
    assert sum(1 for ch in quiet if ch.history_calls) == 1


@pytest.mark.asyncio
async def test_quiet_channel_uncached_is_skipped_without_rest(_tmp_home):
    """No cache entry (e.g. a DM after restart): skipped, never REST-fetched.
    Coverage limit, by design: the quiet path is cache-only."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    now = time.time()
    adapter._restart_recovery.mark_channel_active("981030", now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [])

    await adapter._backfill_missed_messages()
    assert adapter._dispatched == []
    adapter._client.fetch_channel.assert_not_called()


# ── Real dispatch path: overlap and voice-only messages ─────────────────────

def _real_msg(msg_id, author, channel, content="hi"):
    """_make_msg plus the fields the real handler reads off a live message."""
    import datetime as _dt
    m = _make_msg(msg_id, author, channel, content=content)
    m.created_at = _dt.datetime.fromtimestamp(
        ((msg_id >> 22) + _DISCORD_EPOCH_MS) / 1000, tz=_dt.timezone.utc
    )
    m.stickers = []
    m.embeds = []
    return m


def _use_real_dispatch(adapter):
    from plugins.platforms.discord.adapter import DiscordAdapter
    events = []

    async def _capture_event(event):
        events.append(event)

    adapter.handle_message = _capture_event
    adapter._dispatch_incoming_message = DiscordAdapter._dispatch_incoming_message.__get__(adapter)
    adapter._ready_event.set()
    adapter._text_batch_delay_seconds = 0  # deliver live text immediately (no batch timer)
    adapter._is_allowed_user = (
        lambda uid, author, guild=None, is_dm=False, channel_ids=None: str(uid) == "11111"
    )
    return events


class _FakeVoiceAttachment:
    def __init__(self, *, read_exc=None, payload=b"OggS\x00synthetic-voice"):
        self.filename = "voice-message.ogg"
        self.content_type = "audio/ogg"
        self.size = len(payload)
        self.url = "https://cdn.invalid/attachments/expired/voice-message.ogg"
        self.duration = 3.2
        self.waveform = b"\x00\x01"
        self._payload = payload
        self._read_exc = read_exc
        self.reads = 0

    def is_voice_message(self):
        return True

    async def read(self):
        self.reads += 1
        if self._read_exc is not None:
            raise self._read_exc
        return self._payload


def _voice_msg(msg_id, author, channel, att):
    m = _real_msg(msg_id, author, channel, content="")
    m.attachments = [att]
    m.flags = SimpleNamespace(voice=True)
    return m


_FREE = {"DISCORD_IGNORE_NO_MENTION": "false", "DISCORD_REQUIRE_MENTION": "false",
         "DISCORD_AUTO_THREAD": "false"}


@pytest.mark.asyncio
async def test_live_and_backfill_overlap_delivers_exactly_once(_tmp_home):
    """A message delivered live right after reconnect is also in history when
    the sweep runs (transcript not yet written): it reaches the gateway once."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    events = _use_real_dispatch(adapter)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981040)
    _seed_session_for_channel(adapter, store, db, channel, author)
    msg = _real_msg(_snowflake_at(now - 2), author, channel, content="hello after restart")
    channel._messages = [msg]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    with patch.dict(os.environ, _FREE):
        await adapter._dispatch_incoming_message(msg)  # live delivery
        await adapter._backfill_missed_messages()       # sweep sees it too
    assert [e.message_id for e in events] == [str(msg.id)]


@pytest.mark.asyncio
async def test_voice_only_message_in_quiet_channel_recovered_with_audio(_tmp_home):
    """Voice note, no text, sent during the restart: recovered, the audio is
    read through the authenticated session (not the possibly-expired CDN URL),
    and the event carries a local cached file of the voice note."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    events = _use_real_dispatch(adapter)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981041)
    _seed_session_for_channel(adapter, store, db, channel, author)
    att = _FakeVoiceAttachment()
    channel._messages = [_voice_msg(_snowflake_at(now - 4), author, channel, att)]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    from gateway.platforms.base import MessageType
    with patch.dict(os.environ, _FREE):
        await adapter._backfill_missed_messages()
        await adapter._backfill_missed_messages()  # second sweep: in-process dedup
    assert len(events) == 1
    ev = events[0]
    assert ev.message_type == MessageType.VOICE
    assert att.reads == 1
    assert len(ev.media_urls) == 1 and os.path.isfile(ev.media_urls[0])
    with open(ev.media_urls[0], "rb") as fh:
        assert fh.read() == att._payload


@pytest.mark.asyncio
async def test_voice_only_message_failed_download_still_delivered(_tmp_home):
    """Authenticated read fails AND the CDN URL is expired: the voice note is
    still delivered as a VOICE event (downstream STT then records its
    could-not-transcribe marker) instead of being dropped as an empty message."""
    adapter, store, db = _build_adapter_with_store(_tmp_home)
    events = _use_real_dispatch(adapter)
    now = time.time()
    author = _FakeAuthor(11111)
    channel = _TimedChannel(981042)
    _seed_session_for_channel(adapter, store, db, channel, author)
    att = _FakeVoiceAttachment(read_exc=RuntimeError("synthetic read failure"))
    msg = _voice_msg(_snowflake_at(now - 4), author, channel, att)
    channel._messages = [msg]
    adapter._restart_recovery.mark_channel_active(str(channel.id), now=now - 31 * 60)
    _restart_now(adapter, now)
    _wire_client(adapter, [channel])

    from gateway.platforms.base import MessageType
    expired = AsyncMock(side_effect=RuntimeError("synthetic 404 expired url"))
    with patch.dict(os.environ, _FREE), patch(
        "plugins.platforms.discord.adapter.cache_audio_from_url", expired
    ):
        await adapter._backfill_missed_messages()
    assert [e.message_id for e in events] == [str(msg.id)]
    ev = events[0]
    assert ev.message_type == MessageType.VOICE
    assert ev.media_urls == [att.url], "the failed voice note must still be on the event"
    expired.assert_awaited()
