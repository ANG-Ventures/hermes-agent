"""Restart voice regression: a voice-only Discord message recovered by the reconnect
backfill must reach the model exactly once, as its transcript.

Path under test (everything real except the two stubs named below):

    channel.history (synthetic)                       -- fake Discord transport
      -> DiscordAdapter._backfill_missed_messages     -- real
      -> _dispatch_incoming_message / admission       -- real (dedup, allowlist)
      -> DiscordAdapter._handle_message               -- real (attachment caching)
      -> _cache_discord_audio -> cache_audio_from_bytes_async  -- real, writes the Ogg to disk
      -> BasePlatformAdapter.handle_message           -- real (session guard, background task)
      -> GatewayRunner._handle_message                -- real (user authorization)
      -> GatewayRunner._handle_message_with_agent     -- real
      -> _prepare_inbound_message_text -> STT handoff -- real
      -> tools.transcription_tools.transcribe_audio   -- STUB (speech service)
      -> GatewayRunner._run_agent                     -- STUB (the model)

The speech stub decodes the cached file as Ogg Opus (RFC 3533 page CRCs, RFC 7845
OpusHead / OpusTags, packet count) and derives the transcript from what it decoded,
so a transcript only exists if the real attachment bytes reached disk intact.
No ffmpeg / libopus is required; the audio is synthesised here (CELT silence frames).

Scenarios: voice-only backfill (exactly once), live event overlapping the sweep, live
event arriving while the recovered note is mid-STT, live delivery then restart, repeated
boot, speech-service failure, Discord download failure, restart between download and
transcription, unauthorized author, quiet channel.  Synthetic ids and audio only.

One scenario is a strict xfail: it reproduces a gap on main and turns into an XPASS
(a failure) once its fix lands, so the marker must be removed with the fix.
"""
from __future__ import annotations

import asyncio
import os
import struct
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "e2e"))

# Synthetic identities (not real Discord objects).
_BOT_ID = 900000000000000001
_ALLOWED_USER_ID = 900000000000000002
_STRANGER_ID = 900000000000000003
_GUILD_ID = 900000000000000004
_CHANNEL_ID = 900000000000000005


# ── synthetic Ogg Opus ───────────────────────────────────────────────────────

def _ogg_crc_table():
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        table.append(r & 0xFFFFFFFF)
    return table


_CRC_TABLE = _ogg_crc_table()


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) & 0xFF) ^ b]
    return crc


def _ogg_page(packets, *, granule, serial, seq, bos=False, eos=False) -> bytes:
    lacing = []
    for p in packets:
        n = len(p)
        lacing.extend([255] * (n // 255))
        lacing.append(n % 255)
    header_type = (0x02 if bos else 0) | (0x04 if eos else 0)
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, header_type, granule, serial, seq, 0, len(lacing))
    page = header + bytes(lacing) + b"".join(packets)
    crc = _ogg_crc(page)
    return page[:22] + struct.pack("<I", crc) + page[26:]


# TOC 0xF8: config 31 (CELT-only fullband, 20 ms), mono, one frame; 0xFF 0xFE = CELT silence.
_OPUS_SILENCE_20MS = b"\xf8\xff\xfe"
_PRE_SKIP = 312


def synthetic_ogg_opus(duration_ms: int = 1200, serial: int = 0x5EED) -> bytes:
    """A valid Ogg Opus voice note of ``duration_ms`` (multiple of 20) of silence."""
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, _PRE_SKIP, 48000, 0, 0)
    vendor = b"synthetic-test"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    pages = [
        _ogg_page([head], granule=0, serial=serial, seq=0, bos=True),
        _ogg_page([tags], granule=0, serial=serial, seq=1),
    ]
    frames = duration_ms // 20
    per_page = 50
    seq = 2
    done = 0
    while done < frames:
        n = min(per_page, frames - done)
        done += n
        pages.append(_ogg_page(
            [_OPUS_SILENCE_20MS] * n, granule=_PRE_SKIP + done * 960, serial=serial, seq=seq,
            eos=done >= frames,
        ))
        seq += 1
    return b"".join(pages)


def decode_ogg_opus(data: bytes) -> dict:
    """Parse + verify an Ogg Opus stream; raise ValueError on any defect."""
    pos = 0
    packets = []
    partial = b""
    last_granule = 0
    pages = 0
    while pos < len(data):
        if data[pos:pos + 4] != b"OggS":
            raise ValueError(f"bad capture pattern at {pos}")
        (_, _, _htype, granule, _serial, _seq, crc, nseg) = struct.unpack_from("<4sBBqIIIB", data, pos)
        lacing = data[pos + 27:pos + 27 + nseg]
        body_len = sum(lacing)
        end = pos + 27 + nseg + body_len
        if end > len(data):
            raise ValueError("truncated page")
        page = data[pos:end]
        if _ogg_crc(page[:22] + b"\x00\x00\x00\x00" + page[26:]) != crc:
            raise ValueError(f"page CRC mismatch at {pos}")
        body = page[27 + nseg:]
        off = 0
        for lv in lacing:
            partial += body[off:off + lv]
            off += lv
            if lv < 255:
                packets.append(partial)
                partial = b""
        last_granule = granule
        pages += 1
        pos = end
    if len(packets) < 3 or not packets[0].startswith(b"OpusHead") or not packets[1].startswith(b"OpusTags"):
        raise ValueError("not an Opus stream")
    pre_skip = struct.unpack_from("<H", packets[0], 10)[0]
    audio = packets[2:]
    for p in audio:
        if not p or (p[0] >> 3) != 31:
            raise ValueError("unexpected Opus TOC")
    return {"pages": pages, "audio_packets": len(audio),
            "duration_ms": (last_granule - pre_skip) * 1000 // 48000}


# ── speech service stub (decodes, never invents) ─────────────────────────────

class _SpeechStub:
    def __init__(self):
        self.calls: list[str] = []
        self.entered = threading.Event()   # set when a call has started
        self.release = threading.Event()   # a held call waits on this
        self.release.set()
        self.fail_with: str | None = None  # simulate a speech-service outage

    def hold(self):
        self.entered.clear()
        self.release.clear()

    def transcribe(self, path, model=None, source=None):
        self.calls.append(path)
        self.entered.set()
        self.release.wait(timeout=20)
        if self.fail_with:
            return {"success": False, "error": self.fail_with, "provider": "stub"}
        if not isinstance(path, str) or not os.path.isfile(path):
            return {"success": False, "error": "speech stub: not a local file", "provider": "stub"}
        with open(path, "rb") as fh:
            raw = fh.read()
        try:
            info = decode_ogg_opus(raw)
        except ValueError as exc:
            return {"success": False, "error": f"speech stub: decode failed: {exc}", "provider": "stub"}
        return {"success": True, "provider": "stub",
                "transcript": f"synthetic voice note {info['duration_ms']} ms"}

    @staticmethod
    def no_fallback(path):
        return {"success": False, "error": "no local fallback in test", "provider": "none"}


# ── synthetic Discord transport ──────────────────────────────────────────────

class _Author:
    def __init__(self, author_id, name, bot=False):
        self.id = author_id
        self.name = name
        self.display_name = name
        self.bot = bot
        self.roles = []

    def __eq__(self, other):
        return getattr(other, "id", None) == self.id

    def __hash__(self):
        return hash(self.id)


class _VoiceAttachment:
    """Duck-typed discord.Attachment for a native voice note."""

    def __init__(self, data: bytes, *, fail_read: bool = False):
        self._data = data
        self._fail_read = fail_read
        self.filename = "voice-message.ogg"
        self.content_type = "audio/ogg"
        self.size = len(data)
        self.url = "https://cdn.invalid/attachments/0/0/voice-message.ogg"
        self.duration = 1.2
        self.waveform = b"\x00" * 8
        self.read_calls = 0

    def is_voice_message(self):
        return True

    async def read(self, *, use_cached=False):
        self.read_calls += 1
        if self._fail_read:
            raise RuntimeError("synthetic download failure (expired attachment URL)")
        return self._data


class _Channel:
    def __init__(self, channel_id=_CHANNEL_ID, name="voice-notes"):
        self.id = channel_id
        self.name = name
        self.guild = SimpleNamespace(id=_GUILD_ID, name="synthetic-guild")
        self.topic = None
        self.messages: list = []
        self.history_calls = 0
        self.last_message_id = None
        self.send = AsyncMock(return_value=SimpleNamespace(id=1, channel=None))

    def history(self, *, after=None, oldest_first=True, limit=50, before=None):
        self.history_calls += 1
        after_id = getattr(after, "id", None)
        msgs = [m for m in self.messages if after_id is None or m.id > after_id]
        if not oldest_first:
            msgs.reverse()

        async def _gen():
            for m in msgs[:limit]:
                yield m
        return _gen()


def _snowflake_now(offset_s: float = 0.0, seq: int = 0) -> int:
    discord_epoch_ms = 1420070400000
    return ((int((time.time() + offset_s) * 1000) - discord_epoch_ms) << 22) | seq


def _voice_message(channel, author, attachment, *, offset_s=-5.0, seq=1):
    import tests.e2e.conftest  # noqa: F401  installs the discord stub module when discord.py is absent
    import discord
    import datetime as dt
    return SimpleNamespace(
        id=_snowflake_now(offset_s, seq), content="", clean_content="", author=author,
        channel=channel, guild=channel.guild, mentions=[], role_mentions=[], attachments=[attachment],
        type=discord.MessageType.default, reference=None, message_snapshots=[], webhook_id=None,
        created_at=dt.datetime.now(dt.timezone.utc), flags=SimpleNamespace(voice=True),
    )


# ── one "boot" of the gateway ────────────────────────────────────────────────

class _Boot:
    """A freshly constructed runner + Discord adapter sharing durable state with prior boots."""

    def __init__(self, home, channel, speech, model_inputs):
        from tests.e2e.conftest import _make_discord_adapter_wired, make_runner
        from gateway.config import GatewayConfig, Platform
        from gateway.session import SessionStore
        from plugins.platforms.discord.adapter import _DiscordRestartRecoveryState

        runner = make_runner(Platform.DISCORD)
        # Normal authorization: drop make_runner's allow-all stub, use the real gate.
        del runner._is_user_authorized
        # Real turn entry; only the model call is stubbed.
        del runner._handle_message_with_agent

        # Real store over HERMES_HOME/state.db: every boot re-reads the routing index and the
        # transcript that earlier boots wrote (the backfill's dedup authority).
        store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
        db = store._db
        runner.session_store = store
        runner._session_db = db

        async def _model(**kwargs):
            # Stub model. It persists the user row the way the agent loop does
            # (agent/session_persistence.py: platform_message_id is the restart dedup key).
            model_inputs.append(kwargs.get("message"))
            db.append_message(
                session_id=kwargs["session_id"], role="user",
                content=kwargs.get("persist_user_message") or kwargs.get("message"),
                platform_message_id=kwargs.get("inbound_message_id"),
            )
            return {"final_response": "ack", "messages": [], "api_calls": 1}

        runner._run_agent = _model

        adapter, runner = _make_discord_adapter_wired(runner)
        adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)
        adapter._session_store = store
        # What connect() does before on_ready: snapshot the gate env, load the allowlists.
        adapter._snapshot_gate_env()
        adapter._allowed_user_ids = adapter._get_allowed_users()
        adapter._allowed_role_ids = adapter._get_allowed_roles()
        adapter._ready_event.set()
        bot = _Author(_BOT_ID, "bot", bot=True)
        adapter._client = SimpleNamespace(
            user=bot,
            get_channel=lambda cid: channel if int(cid) == channel.id else None,
            fetch_channel=AsyncMock(return_value=channel),
        )
        self.runner, self.adapter, self.store, self.db = runner, adapter, store, db

    async def settle(self, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tasks = [t for t in getattr(self.adapter, "_background_tasks", set()) if not t.done()]
            if not tasks:
                await asyncio.sleep(0.05)
                tasks = [t for t in getattr(self.adapter, "_background_tasks", set()) if not t.done()]
                if not tasks:
                    return
            await asyncio.wait(tasks, timeout=0.2)
        raise AssertionError("gateway did not settle")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", str(_ALLOWED_USER_ID))
    monkeypatch.setenv("DISCORD_REQUIRE_MENTION", "false")
    monkeypatch.setenv("DISCORD_AUTO_THREAD", "false")
    monkeypatch.setenv("DISCORD_HISTORY_BACKFILL", "false")
    for var in ("DISCORD_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS",
                "TERMINAL_ENV"):  # local backend: the agent-visible cache path is the host path
        monkeypatch.delenv(var, raising=False)
    # Transient-STT retry backoff (2 s, 5 s) collapsed to zero; the attempt count is unchanged.
    monkeypatch.setattr("gateway.run_inbound._STT_RETRY_DELAYS_S", (0.0, 0.0), raising=False)
    speech = _SpeechStub()
    monkeypatch.setattr("tools.transcription_tools.transcribe_audio", speech.transcribe)
    monkeypatch.setattr("tools.transcription_tools.transcribe_audio_local_fallback", speech.no_fallback)
    return SimpleNamespace(home=tmp_path, speech=speech, channel=_Channel(), model_inputs=[])


def _boot(env) -> _Boot:
    b = _Boot(env.home, env.channel, env.speech, env.model_inputs)
    # The channel was active before the restart (the drain-window mark).
    b.adapter._restart_recovery.mark_channel_active(str(env.channel.id))
    return b


def _transcripts(env):
    return [m for m in env.model_inputs if m and "synthetic voice note" in m]


# ── tests ────────────────────────────────────────────────────────────────────

def test_synthetic_ogg_opus_round_trips():
    data = synthetic_ogg_opus(1200)
    info = decode_ogg_opus(data)
    assert info == {"pages": 4, "audio_packets": 60, "duration_ms": 1200}
    corrupt = bytearray(data)
    corrupt[-1] ^= 0xFF
    with pytest.raises(ValueError):
        decode_ogg_opus(bytes(corrupt))


@pytest.mark.asyncio
async def test_voice_only_backfill_reaches_model_once_as_transcript(env):
    boot = _boot(env)
    att = _VoiceAttachment(synthetic_ogg_opus(1200))
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"), att)
    env.channel.messages = [msg]

    await boot.adapter._backfill_missed_messages()
    await boot.settle()

    assert att.read_calls >= 1, "the voice attachment was never downloaded"
    assert len(env.speech.calls) == 1, env.speech.calls
    assert os.path.isfile(env.speech.calls[0]), "STT must receive the cached local file"
    assert len(env.model_inputs) == 1, env.model_inputs
    assert "synthetic voice note 1200 ms" in env.model_inputs[0]
    assert "(The user sent a message with no text content)" not in env.model_inputs[0]
    # The recovered turn is now in the transcript under the Discord message id.
    assert _persisted_ids(boot) == [str(msg.id)]


def _persisted_ids(boot) -> list[str]:
    ids = []
    for entry in list(boot.store._entries.values()):
        for row in boot.db.get_messages(entry.session_id):
            if row.get("role") == "user" and row.get("platform_message_id"):
                ids.append(str(row["platform_message_id"]))
    return ids


@pytest.mark.asyncio
async def test_live_event_overlapping_backfill_reaches_model_once(env):
    """The live gateway event and the reconnect sweep see the same voice note at once."""
    boot = _boot(env)
    att = _VoiceAttachment(synthetic_ogg_opus(1000))
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"), att)
    env.channel.messages = [msg]

    await asyncio.gather(
        boot.adapter._dispatch_incoming_message(msg),   # live on_message delivery
        boot.adapter._backfill_missed_messages(),       # reconnect sweep
    )
    await boot.settle()

    assert len(env.speech.calls) == 1, env.speech.calls
    assert _transcripts(env) == ['"synthetic voice note 1000 ms"'], env.model_inputs
    assert len(env.model_inputs) == 1, env.model_inputs


@pytest.mark.asyncio
async def test_live_delivery_then_restart_recovers_nothing(env):
    """Delivered live before the restart: the next boot's sweep must skip it."""
    first = _boot(env)
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(800)))
    env.channel.messages = [msg]
    await first.adapter._dispatch_incoming_message(msg)
    await first.settle()
    assert len(env.model_inputs) == 1

    second = _boot(env)
    await second.adapter._backfill_missed_messages()
    await second.settle()

    assert len(env.speech.calls) == 1, env.speech.calls
    assert len(env.model_inputs) == 1, env.model_inputs


@pytest.mark.asyncio
async def test_repeated_boot_recovers_voice_note_once(env):
    """Three boots in a row each run the reconnect sweep over the same history."""
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(1200)))
    env.channel.messages = [msg]
    for _ in range(3):
        boot = _boot(env)
        await boot.adapter._backfill_missed_messages()
        await boot.settle()

    assert len(env.speech.calls) == 1, env.speech.calls
    assert _transcripts(env) == ['"synthetic voice note 1200 ms"'], env.model_inputs
    assert len(env.model_inputs) == 1, env.model_inputs
    assert _persisted_ids(boot) == [str(msg.id)]


@pytest.mark.asyncio
async def test_download_failure_does_not_silently_lose_voice_note(env):
    """Attachment download fails on the first boot (read() and the CDN URL both fail).

    Acceptable outcomes: the model is told on that boot that a voice note arrived and could
    not be transcribed, OR the note stays recoverable and the next boot (download working)
    delivers its transcript. Not acceptable: nothing reaches the model and nothing is left
    to recover, or a transcript is invented.
    """
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(1200), fail_read=True))
    env.channel.messages = [msg]

    async def _expired_url(url, ext=".ogg"):
        raise RuntimeError("synthetic HTTP 404 for expired attachment URL")

    with patch("plugins.platforms.discord.adapter.cache_audio_from_url", _expired_url):
        first = _boot(env)
        await first.adapter._backfill_missed_messages()
        await first.settle()

    first_boot_inputs = list(env.model_inputs)
    assert not _transcripts(env), f"a transcript was invented: {first_boot_inputs}"
    told = [m for m in first_boot_inputs if m and "could not be transcribed" in m]

    # Next boot: the attachment downloads again (fresh history fetch).
    msg.attachments = [_VoiceAttachment(synthetic_ogg_opus(1200))]
    second = _boot(env)
    await second.adapter._backfill_missed_messages()
    await second.settle()
    recovered = _transcripts(env)

    # A download error is not a speech-service error: the speech service must never be
    # handed the remote URL, and the model must never be told the audio sits at a local
    # path that does not exist.
    assert all(os.path.isfile(c) for c in env.speech.calls), (
        f"speech service was handed something that is not a downloaded file: {env.speech.calls}"
    )
    for text in told:
        claimed = _claimed_audio_path(text)
        assert claimed is None or os.path.isfile(claimed), (
            f"download failure reported as a transcription failure of a file that does not exist: {text!r}"
        )

    assert told or recovered, (
        "voice note silently lost: no failure notice reached the model on the failing boot "
        f"and the next boot recovered nothing (model inputs: {env.model_inputs})"
    )
    assert len(told) + len(recovered) == 1, (
        f"voice note delivered more than once across boots: {env.model_inputs}"
    )


@pytest.mark.asyncio
async def test_unauthorized_voice_note_is_neither_downloaded_nor_transcribed(env):
    boot = _boot(env)
    stranger_att = _VoiceAttachment(synthetic_ogg_opus(600))
    owner_att = _VoiceAttachment(synthetic_ogg_opus(1400))
    env.channel.messages = [
        _voice_message(env.channel, _Author(_STRANGER_ID, "stranger"), stranger_att, seq=1),
        _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"), owner_att, seq=2),
    ]

    await boot.adapter._backfill_missed_messages()
    await boot.settle()

    assert stranger_att.read_calls == 0, "unauthorized audio must never be downloaded"
    assert _transcripts(env) == ['"synthetic voice note 1400 ms"'], env.model_inputs
    assert len(env.speech.calls) == 1, env.speech.calls
    assert len(env.model_inputs) == 1, env.model_inputs


@pytest.mark.asyncio
async def test_voice_note_in_quiet_channel_is_recovered(env):
    """Restart after 31 min of channel silence; the voice note itself is seconds old."""
    boot = _Boot(env.home, env.channel, env.speech, env.model_inputs)
    boot.adapter._restart_recovery.mark_channel_active(str(env.channel.id), now=time.time() - 31 * 60)
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(1200)), offset_s=-5.0)
    env.channel.messages = [msg]
    # What the fresh gateway connect fills into the client cache: the channel's newest message.
    env.channel.last_message_id = msg.id

    await boot.adapter._backfill_missed_messages()
    await boot.settle()

    assert _transcripts(env) == ['"synthetic voice note 1200 ms"'], (
        f"quiet-channel voice note not recovered (history scans: {env.channel.history_calls})"
    )


def _claimed_audio_path(text: str):
    """The exact path after "the audio is available at: ", without any trailing instruction
    ("<path>. Do not guess ...]") or the closing bracket."""
    marker = "the audio is available at: "
    if marker not in text:
        return None
    rest = text.split(marker, 1)[1]
    end = min(i for i in (rest.find("]"), rest.find(". "), len(rest)) if i >= 0)
    return rest[:end]


async def _drain_other_tasks(timeout=10.0):
    """Let detached gateway tasks (post-stop persistence, STT upgrade) finish."""
    me = asyncio.current_task()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=0.2)


@pytest.mark.asyncio
async def test_speech_service_failure_is_reported_with_the_downloaded_audio(env):
    """Download succeeds, the speech service answers HTTP 503 every time: three attempts on
    the same cached file, then exactly one terminal input reaches the model, naming that file."""
    env.speech.fail_with = "synthetic speech-service outage (HTTP 503)"
    boot = _boot(env)
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(1200)))
    env.channel.messages = [msg]

    await boot.adapter._backfill_missed_messages()
    await boot.settle()

    assert len(env.speech.calls) == 3, env.speech.calls
    assert len(set(env.speech.calls)) == 1, f"retries must reuse the same file: {env.speech.calls}"
    stt_path = env.speech.calls[0]
    assert os.path.isfile(stt_path), stt_path
    assert not _transcripts(env), env.model_inputs
    assert len(env.model_inputs) == 1, env.model_inputs
    assert "could not be transcribed" in env.model_inputs[0]
    assert "unavailable after 3 attempts" in env.model_inputs[0], env.model_inputs[0]
    claimed = _claimed_audio_path(env.model_inputs[0])
    assert claimed == os.path.abspath(stt_path), (claimed, stt_path, env.model_inputs[0])
    with open(claimed, "rb") as fh:
        assert decode_ogg_opus(fh.read())["duration_ms"] == 1200


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    reason="on main the cancelled turn's post-stop hand-off persists the user row (later upgraded "
           "to the transcript) under the Discord message id, so the next boot's sweep skips it and "
           "no turn ever carries the transcript to the model. Needs a gateway/STT decision; drop "
           "this marker when a fix lands.",
)
async def test_interruption_after_download_before_transcription_delivers_one_transcript(env):
    """Restart lands after the voice note is downloaded and while STT is in flight.

    Boot 1's in-flight turn is cancelled (the restart drain cancelling a running turn);
    boot 2 runs the reconnect sweep. Across both boots exactly one turn carrying the
    correct transcript must reach the model.
    """
    att = _VoiceAttachment(synthetic_ogg_opus(1200))
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"), att)
    env.channel.messages = [msg]

    env.speech.hold()
    first = _boot(env)
    sweep = asyncio.create_task(first.adapter._backfill_missed_messages())
    assert await asyncio.to_thread(env.speech.entered.wait, 15), "STT never started"
    assert att.read_calls >= 1 and os.path.isfile(env.speech.calls[0])
    assert env.model_inputs == [], "model reached before STT finished"

    # Restart: cancel every in-flight gateway task of boot 1, then let STT return.
    await sweep
    inflight = [t for t in first.adapter._background_tasks if not t.done()]
    assert inflight, "no in-flight turn to interrupt"
    for t in inflight:
        t.cancel()
    await asyncio.gather(*inflight, return_exceptions=True)
    env.speech.release.set()
    await _drain_other_tasks()

    second = _boot(env)
    await second.adapter._backfill_missed_messages()
    await second.settle()
    await _drain_other_tasks()

    assert _transcripts(env) == ['"synthetic voice note 1200 ms"'], (
        f"after an interrupted transcription the voice note must reach the model once as its "
        f"transcript; model inputs: {env.model_inputs}; speech calls: {len(env.speech.calls)}"
    )
    assert len(env.model_inputs) == 1, env.model_inputs


@pytest.mark.asyncio
async def test_live_replay_while_recovered_voice_note_is_transcribing(env):
    """The live event for the same note arrives while the backfill's turn is mid-STT."""
    boot = _boot(env)
    msg = _voice_message(env.channel, _Author(_ALLOWED_USER_ID, "owner"),
                         _VoiceAttachment(synthetic_ogg_opus(1000)))
    env.channel.messages = [msg]

    env.speech.hold()
    await boot.adapter._backfill_missed_messages()
    assert await asyncio.to_thread(env.speech.entered.wait, 15), "STT never started"
    await boot.adapter._dispatch_incoming_message(msg)   # live delivery overlaps the replay
    env.speech.release.set()
    await boot.settle()
    await _drain_other_tasks()

    assert len(env.speech.calls) == 1, env.speech.calls
    assert _transcripts(env) == ['"synthetic voice note 1000 ms"'], env.model_inputs
    assert len(env.model_inputs) == 1, env.model_inputs
