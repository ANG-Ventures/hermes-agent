"""Telegram voice note through a gateway restart, after Telegram forgot the update.

Path under test (everything real except the two stubs named below):

    TelegramStandin getUpdates / getFile / file download     -- synthetic Bot API over real HTTP
      -> python-telegram-bot Updater + TelegramApplication   -- real (offset confirm, admission)
      -> TelegramAdapter._handle_media_message               -- real (auth, download, cache)
      -> BasePlatformAdapter.handle_message                  -- real
      -> GatewayRunner._handle_message                       -- real (user authorization)
      -> GatewayRunner._handle_message_with_agent            -- real (STT hand-off)
      -> tools.transcription_tools.transcribe_audio          -- STUB (speech service, decodes the Ogg)
      -> GatewayRunner._run_agent                            -- STUB (the model)

Every scenario lets the poller confirm the update's offset BEFORE the restart, so Telegram never
redelivers it: whatever reaches the model on the next boot came from local durable state.
Synthetic ids and audio only.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import struct
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest


def _evict_mocked_telegram() -> None:
    """Drop MagicMock ``telegram`` stand-ins installed by other test files (same trap and fix as
    ``tests/plugins/test_telegram_polling_progress_ptb.py``): a real package has a str ``__file__``."""
    poisoned = [name for name in list(sys.modules)
                if (name == "telegram" or name.startswith("telegram."))
                and not isinstance(getattr(sys.modules[name], "__file__", None), str)]
    if not poisoned:
        return
    for name in poisoned:
        del sys.modules[name]
    for mod_name in ("plugins.platforms.telegram.update_admission", "plugins.platforms.telegram.adapter"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            importlib.reload(mod)


_evict_mocked_telegram()
pytest.importorskip("telegram", reason="python-telegram-bot not installed")
pytest.importorskip("aiohttp", reason="the stand-in Bot API server needs aiohttp")
from gateway.config import GatewayConfig, Platform, PlatformConfig  # noqa: E402
from plugins.platforms.telegram.adapter import TelegramAdapter  # noqa: E402
from tests.fakes.platforms.telegram_standin import TelegramStandin  # noqa: E402

USER = 111
STRANGER = 222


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
        lacing.extend([255] * (len(p) // 255))
        lacing.append(len(p) % 255)
    header_type = (0x02 if bos else 0) | (0x04 if eos else 0)
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, header_type, granule, serial, seq, 0, len(lacing))
    page = header + bytes(lacing) + b"".join(packets)
    return page[:22] + struct.pack("<I", _ogg_crc(page)) + page[26:]


_OPUS_SILENCE_20MS = b"\xf8\xff\xfe"  # TOC config 31 (CELT FB 20 ms), mono, one frame; CELT silence
_PRE_SKIP = 312


def synthetic_ogg_opus(duration_ms: int = 1200, serial: int = 0x5EED) -> bytes:
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, _PRE_SKIP, 48000, 0, 0)
    vendor = b"synthetic-test"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    pages = [_ogg_page([head], granule=0, serial=serial, seq=0, bos=True),
             _ogg_page([tags], granule=0, serial=serial, seq=1)]
    frames, done, seq = duration_ms // 20, 0, 2
    while done < frames:
        n = min(50, frames - done)
        done += n
        pages.append(_ogg_page([_OPUS_SILENCE_20MS] * n, granule=_PRE_SKIP + done * 960, serial=serial,
                               seq=seq, eos=done >= frames))
        seq += 1
    return b"".join(pages)


def decode_ogg_opus(data: bytes) -> dict:
    """Parse + verify an Ogg Opus stream (page CRCs, OpusHead/OpusTags, TOC); ValueError on defect."""
    pos, packets, partial, last_granule, pages = 0, [], b"", 0, 0
    while pos < len(data):
        if data[pos:pos + 4] != b"OggS":
            raise ValueError(f"bad capture pattern at {pos}")
        (_, _, _ht, granule, _serial, _seq, crc, nseg) = struct.unpack_from("<4sBBqIIIB", data, pos)
        lacing = data[pos + 27:pos + 27 + nseg]
        end = pos + 27 + nseg + sum(lacing)
        if end > len(data):
            raise ValueError("truncated page")
        page = data[pos:end]
        if _ogg_crc(page[:22] + b"\x00\x00\x00\x00" + page[26:]) != crc:
            raise ValueError(f"page CRC mismatch at {pos}")
        body, off = page[27 + nseg:], 0
        for lv in lacing:
            partial += body[off:off + lv]
            off += lv
            if lv < 255:
                packets.append(partial)
                partial = b""
        last_granule, pages, pos = granule, pages + 1, end
    if len(packets) < 3 or not packets[0].startswith(b"OpusHead") or not packets[1].startswith(b"OpusTags"):
        raise ValueError("not an Opus stream")
    pre_skip = struct.unpack_from("<H", packets[0], 10)[0]
    for p in packets[2:]:
        if not p or (p[0] >> 3) != 31:
            raise ValueError("unexpected Opus TOC")
    return {"pages": pages, "audio_packets": len(packets) - 2,
            "duration_ms": (last_granule - pre_skip) * 1000 // 48000}


# ── speech service stub (decodes, never invents) ─────────────────────────────

class _SpeechStub:
    def __init__(self):
        self.calls: List[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.fail_with: List[str] = []  # one error string per failing call, consumed in order

    def hold(self):
        self.entered.clear()
        self.release.clear()

    def transcribe(self, path, model=None, source=None):
        self.calls.append(path)
        self.entered.set()
        self.release.wait(timeout=20)
        if self.fail_with:
            return {"success": False, "error": self.fail_with.pop(0), "provider": "stub"}
        if not isinstance(path, str) or not os.path.isfile(path):
            return {"success": False, "error": "speech stub: not a local file", "provider": "stub"}
        with open(path, "rb") as fh:
            raw = fh.read()
        try:
            info = decode_ogg_opus(raw)
        except ValueError as exc:
            return {"success": False, "error": f"speech stub: decode failed: {exc}", "provider": "stub"}
        return {"success": True, "provider": "stub", "transcript": f"synthetic voice note {info['duration_ms']} ms"}

    @staticmethod
    def no_fallback(path):
        return {"success": False, "error": "no local fallback in test", "provider": "none"}


# ── synthetic Bot API ────────────────────────────────────────────────────────

class _Standin(TelegramStandin):
    """Adds voice / audio-file inbound and per-file download faults."""

    def __init__(self):
        super().__init__()
        self.download_faults: Dict[str, List[int]] = {}  # file path -> HTTP statuses to answer first
        self.download_hold: Dict[str, threading.Event] = {}
        self.downloads: List[str] = []

    async def _file(self, request):
        from aiohttp import web
        path = request.match_info["path"]
        self.downloads.append(path)
        gate = self.download_hold.get(path)
        if gate is not None:
            await asyncio.to_thread(gate.wait, 20)
        statuses = self.download_faults.get(path) or []
        if statuses:
            self.record("file_download", {"path": path}, None, faulted=True)
            return web.Response(status=statuses.pop(0))
        return await super()._file(request)

    def _media(self, user_id: int, kind: str, data: bytes, ext: str, **meta: Any) -> Dict[str, Any]:
        fid = f"{kind}-{len(self.files) + 1}"
        self.files[fid] = data
        self.file_paths[fid] = f"{kind}/{fid}{ext}"
        chat = {"id": int(user_id), "type": "private", "first_name": "Tester", "username": f"user{user_id}"}
        return self._inbound(chat, user_id, **{kind: {"file_id": fid, "file_unique_id": f"u-{fid}",
                                                      "file_size": len(data), **meta}})

    def voice(self, user_id: int, data: bytes) -> Dict[str, Any]:
        return self._media(user_id, "voice", data, ".oga", duration=1, mime_type="audio/ogg")

    def audio_file(self, user_id: int, data: bytes) -> Dict[str, Any]:
        return self._media(user_id, "audio", data, ".ogg", duration=1, mime_type="audio/ogg", file_name="memo.ogg")

    def pending(self) -> int:
        with self._lock:
            return len(self._updates)

    def file_path_of(self, update: Dict[str, Any]) -> str:
        msg = update["message"]
        media = msg.get("voice") or msg.get("audio")
        return self.file_paths[media["file_id"]]

    def chat_texts(self, chat_id: int) -> List[str]:
        return [str(c.params.get("text") or "") for c in self.calls_of("sendMessage")
                if not c.faulted and str(c.params.get("chat_id")) == str(chat_id)]


# ── one "boot" of the gateway ────────────────────────────────────────────────

class _Boot:
    """A fresh runner + real Telegram adapter, sharing HERMES_HOME (state.db, receipts) with prior boots."""

    def __init__(self, env, **extra: Any):
        from tests.e2e.conftest import make_runner
        from gateway.session import SessionStore

        runner = make_runner(Platform.TELEGRAM)
        del runner._is_user_authorized          # real authorization gate
        runner.pairing_store.is_approved.return_value = False  # no pairing grant: the allowlist decides
        del runner._handle_message_with_agent   # real turn entry; only the model is stubbed
        store = SessionStore(sessions_dir=env.home / "sessions", config=GatewayConfig())
        db = store._db
        runner.session_store, runner._session_db = store, db

        async def _model(**kwargs):
            env.model_inputs.append(kwargs.get("message"))
            env.histories.append(list(kwargs.get("history") or []))
            db.append_message(session_id=kwargs["session_id"], role="user",
                              content=kwargs.get("persist_user_message") or kwargs.get("message"),
                              platform_message_id=kwargs.get("inbound_message_id"))
            return {"final_response": "ack", "messages": [], "api_calls": 1}

        runner._run_agent = _model
        _full_shutdown_fields(runner)
        adapter = TelegramAdapter(PlatformConfig(enabled=True, token=env.standin.token, extra={
            "base_url": env.standin.api_base, "base_file_url": env.standin.file_base,
            "require_mention": True, **extra}))
        adapter.set_message_handler(runner._handle_message)
        adapter._session_store = store
        runner.adapters[Platform.TELEGRAM] = adapter
        self.env, self.runner, self.adapter, self.store, self.db = env, runner, adapter, store, db

    async def start(self):
        assert await self.adapter.connect() is True
        await _wait(lambda: self.env.standin.calls_of("getUpdates"), "polling started")
        return self

    def inflight(self) -> List[asyncio.Task]:
        return [t for t in getattr(self.adapter, "_background_tasks", set()) if not t.done()]

    async def settle(self, timeout: float = 15.0):
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            if self.inflight() or self.adapter._inflight_update_ids:
                quiet = 0
            else:
                quiet += 1
                if quiet >= 6:
                    return
            await asyncio.sleep(0.05)
        raise AssertionError("gateway did not settle")

    async def restart(self):
        """This boot's half of a gateway restart: the runner's full ``stop(restart=True)`` (drain flag,
        early queue sweeps, drain wait, adapter teardown with the restart sink, late sweep), not the
        adapter teardown alone."""
        await asyncio.wait_for(self.runner.stop(restart=True), timeout=60)

    async def replay_restart_spool(self):
        """The next boot's startup restore: spooled follow-ups loaded and handed to the adapter."""
        await self.runner._load_restart_followups()
        await self.runner._drain_startup_restore_queue()


def _full_shutdown_fields(runner) -> None:
    """State ``GatewayRunner.stop()`` reads that the e2e ``make_runner`` double leaves out (the same
    fields ``tests/gateway/restart_test_helpers.make_restart_runner`` sets)."""
    from collections import OrderedDict
    from unittest.mock import MagicMock

    defaults = dict(
        _running=True, _session_initiated_restart={}, _resumed_this_boot=set(),
        _replay_marked_during_stop=set(), _signal_initiated_shutdown=False,
        _detached_restart_helper_started=False, _restart_command_source=None,
        _session_model_overrides={}, _session_sources=OrderedDict(), _session_sources_max=512,
        _restart_after_turn_timeout=1.0, _cron_drain_timeout=1.0, _signal_interrupt_grace_timeout=1.0,
    )
    for name, value in defaults.items():
        if name not in runner.__dict__:
            setattr(runner, name, value)
    runner._restart_drain_timeout = 0.5   # a turn held before the model must not hold the drain
    runner._shutdown_all_gateway_honcho = lambda: None
    runner._update_runtime_status = MagicMock()
    runner.delivery_router = MagicMock()


async def _wait(pred, what: str, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)


async def _drain_other_tasks(timeout: float = 10.0):
    me = asyncio.current_task()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=0.2)


async def _confirmed(standin: _Standin, update: Dict[str, Any]):
    """Telegram forgot the update: a later getUpdates carried an offset past it."""
    uid = update["update_id"]
    await _wait(lambda: any(int(c.params.get("offset") or 0) > uid for c in standin.calls_of("getUpdates")),
                f"offset confirmed past {uid}")
    assert standin.pending() == 0


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(USER))
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", str(USER))  # no first-contact "set a home channel" notice
    monkeypatch.setenv("HERMES_TELEGRAM_NOTIFICATIONS", "all")
    monkeypatch.setenv("HERMES_TELEGRAM_DISABLE_FALLBACK_IPS", "1")
    monkeypatch.setenv("HERMES_TELEGRAM_TEXT_BATCH_DELAY_SECONDS", "0")
    monkeypatch.setenv("HERMES_TELEGRAM_TEXT_BATCH_SPLIT_DELAY_SECONDS", "0")
    for var in ("TELEGRAM_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS", "TERMINAL_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("gateway.run_inbound._STT_RETRY_DELAYS_S", (0.0, 0.0), raising=False)
    speech = _SpeechStub()
    monkeypatch.setattr("tools.transcription_tools.transcribe_audio", speech.transcribe)
    monkeypatch.setattr("tools.transcription_tools.transcribe_audio_local_fallback", speech.no_fallback)
    standin = _Standin()
    standin.start()
    try:
        yield SimpleNamespace(home=tmp_path, speech=speech, standin=standin, model_inputs=[], histories=[])
    finally:
        speech.release.set()
        standin.stop()


def _transcripts(env) -> List[str]:
    return [m for m in env.model_inputs if m and "synthetic voice note" in m]


def _in_context(env) -> int:
    """How many times the last turn's model context (history + message) carries a voice transcript."""
    rows = [str(r.get("content") or "") for r in env.histories[-1] if r.get("role") == "user"]
    return sum("synthetic voice note" in t for t in rows + [env.model_inputs[-1] or ""])


# ── tests ────────────────────────────────────────────────────────────────────

def _spooled(env) -> List[str]:
    d = env.home / "gateway" / "restart_followups"
    return sorted(p.name for p in d.glob("*.json")) if d.exists() else []


async def _second_boot(env, **extra) -> "_Boot":
    boot = await _Boot(env, **extra).start()
    await boot.replay_restart_spool()
    await asyncio.sleep(0.3)
    await boot.settle()   # the replayed turn is an adapter background task; the poller runs on
    return boot


def test_synthetic_ogg_opus_round_trips():
    data = synthetic_ogg_opus(1200)
    assert decode_ogg_opus(data) == {"pages": 4, "audio_packets": 60, "duration_ms": 1200}
    corrupt = bytearray(data)
    corrupt[-1] ^= 0xFF
    with pytest.raises(ValueError):
        decode_ogg_opus(bytes(corrupt))


@pytest.mark.asyncio
async def test_live_voice_note_reaches_model_once_as_transcript(env):
    boot = await _Boot(env).start()
    try:
        update = env.standin.voice(USER, synthetic_ogg_opus(1200))
        await _wait(lambda: env.model_inputs, "model input")
        await _confirmed(env.standin, update)
        await boot.settle()
        assert len(env.speech.calls) == 1 and os.path.isfile(env.speech.calls[0]), env.speech.calls
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
        assert "synthetic voice note 1200 ms" in env.model_inputs[0]
    finally:
        await boot.adapter.disconnect()


@pytest.mark.asyncio
async def test_live_audio_file_is_a_file_note_not_stt(env):
    """Policy: a Telegram audio FILE is handed to the model as a saved file, never transcribed."""
    boot = await _Boot(env).start()
    try:
        env.standin.audio_file(USER, synthetic_ogg_opus(800))
        await _wait(lambda: env.model_inputs, "model input")
        await boot.settle()
        assert env.speech.calls == []
        assert len(env.model_inputs) == 1 and "audio file attachment" in env.model_inputs[0], env.model_inputs
    finally:
        await boot.adapter.disconnect()


@pytest.mark.asyncio
async def test_restart_mid_transcription_recovers_one_transcript(env):
    env.speech.hold()
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1200))
    assert await asyncio.to_thread(env.speech.entered.wait, 15), "STT never started"
    await _confirmed(env.standin, update)
    assert env.model_inputs == []
    await first.restart()
    env.speech.release.set()
    await _drain_other_tasks()
    assert len(_spooled(env)) == 1

    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, (
            f"model inputs {env.model_inputs}; speech calls {env.speech.calls}")
        assert "synthetic voice note 1200 ms" in env.model_inputs[0]
        assert _in_context(env) == 1, env.histories[-1]
        assert _spooled(env) == []
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_two_successive_restarts_mid_transcription_deliver_once(env):
    env.speech.hold()
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1000))
    assert await asyncio.to_thread(env.speech.entered.wait, 15)
    await _confirmed(env.standin, update)
    await first.restart()
    env.speech.release.set()
    await _drain_other_tasks()

    env.speech.hold()
    second = await _Boot(env).start()
    replay = asyncio.create_task(second.replay_restart_spool())
    assert await asyncio.to_thread(env.speech.entered.wait, 15), "the replay never reached STT"
    await replay
    assert env.model_inputs == []
    await second.restart()
    env.speech.release.set()
    await _drain_other_tasks()

    third = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
        assert _in_context(env) == 1, env.histories[-1]
        assert _spooled(env) == []
    finally:
        await third.adapter.disconnect()


@pytest.mark.asyncio
async def test_restart_after_download_before_transcription_recovers_one_transcript(env, monkeypatch):
    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier

    async def _parked(self, session_id):  # the turn's last await before STT starts
        parked.set()
        await gate.wait()
        return await original(self, session_id)

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1000))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    assert env.speech.calls == [] and env.model_inputs == []
    await first.restart()
    await _drain_other_tasks()
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)

    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, (
            f"model inputs {env.model_inputs}; speech calls {env.speech.calls}")
        assert all(os.path.isfile(c) for c in env.speech.calls)
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_download_finishing_during_drain_teardown_is_spooled_not_refused(env):
    """The runner drains (refuses new turns) before adapter teardown; a download teardown waits
    for must reach the restart spool, not the drain refusal."""
    first = await _Boot(env).start()
    path = f"voice/voice-{len(env.standin.files) + 1}.oga"
    gate = env.standin.download_hold[path] = threading.Event()
    update = env.standin.voice(USER, synthetic_ogg_opus(900))
    await _wait(lambda: path in env.standin.downloads, "download started")
    await _confirmed(env.standin, update)
    first.runner._draining = True   # as run_shutdown sets it before tearing adapters down
    restart = asyncio.create_task(first.restart())
    await asyncio.sleep(0.3)
    gate.set()
    await restart
    await _drain_other_tasks()
    assert len(_spooled(env)) == 1, _spooled(env)
    assert env.model_inputs == [] and env.speech.calls == []

    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
        assert "synthetic voice note 900 ms" in env.model_inputs[0]
    finally:
        await second.adapter.disconnect()


async def _voice_reaching_the_drain_gate(env, monkeypatch, *, spool_delay_s: float = 0.0, fail_first: int = 0,
                                        settle: bool = True):
    """The runner drains on another chat's turn, adapters still up, and a voice note whose download
    finishes in this idle chat reaches the drain gate. ``spool_delay_s`` slows every restart spool
    write; ``fail_first`` makes the first writes fail. Returns (boot, spool write attempts)."""
    from gateway.run import GatewayRunner

    real_preserve = GatewayRunner._preserve_followup_across_restart
    writes: List[Any] = []

    async def _preserve(self, key, ev, pending, *args, **kwargs):
        writes.append(ev)
        await asyncio.sleep(spool_delay_s)
        if len(writes) <= fail_first:
            return False
        return await real_preserve(self, key, ev, pending, *args, **kwargs)

    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", _preserve)
    env.real_preserve = real_preserve
    first = await _Boot(env).start()
    path = f"voice/voice-{len(env.standin.files) + 1}.oga"
    gate = env.standin.download_hold[path] = threading.Event()
    update = env.standin.voice(USER, synthetic_ogg_opus(800))
    await _wait(lambda: path in env.standin.downloads, "download started")
    await _confirmed(env.standin, update)
    first.runner._draining = True   # draining, adapter teardown not started
    gate.set()
    if settle:
        await first.settle()
    else:   # teardown starts the moment the note reaches the drain gate
        await _wait(lambda: writes or first.adapter._pending_messages, "note at the drain gate")
    return first, writes


async def _after_drain_gate_restart(env, monkeypatch, first):
    from gateway.run import GatewayRunner

    await first.restart()
    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", env.real_preserve)
    await _drain_other_tasks()
    assert _spooled(env), "the note must reach the restart spool"   # writers are at-least-once
    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
        assert "synthetic voice note 800 ms" in env.model_inputs[0]
        assert _spooled(env) == []
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_voice_finishing_download_while_runner_drains_is_spooled_not_refused(env, monkeypatch):
    """No refusal and no write at the drain gate: the note waits in the chat's pending slot, the turn
    ends, the shutdown spools it, and the next boot replays it once."""
    first, writes = await _voice_reaching_the_drain_gate(env, monkeypatch)
    assert env.standin.chat_texts(USER) == [], "no refusal for a note Telegram will not redeliver"
    assert env.model_inputs == [] and env.speech.calls == []
    assert writes == [] and _spooled(env) == []
    parked = list(first.adapter._pending_messages.values())
    assert len(parked) == 1 and parked[0]._restart_pending, parked
    assert not first.inflight(), "the parked note must not be started again as a turn"
    await _after_drain_gate_restart(env, monkeypatch, first)


@pytest.mark.asyncio
async def test_slow_spool_write_of_a_drain_gate_note_replays_once(env, monkeypatch):
    """Operator timeline 1 (774f9d91): teardown starts while the note is at the drain gate and each
    write takes 1.5 s. However many writers record it, the next boot replays it once."""
    first, writes = await _voice_reaching_the_drain_gate(env, monkeypatch, spool_delay_s=1.5, settle=False)
    await _after_drain_gate_restart(env, monkeypatch, first)
    assert writes, writes


@pytest.mark.asyncio
async def test_failed_spool_write_of_a_drain_gate_note_replays_once(env, monkeypatch):
    """Operator timeline 2 (774f9d91): the first write fails; the note stays in the slot, a later
    writer records it, and the next boot replays it once."""
    first, writes = await _voice_reaching_the_drain_gate(env, monkeypatch, fail_first=1)
    await _after_drain_gate_restart(env, monkeypatch, first)
    assert len(writes) >= 2 and writes[0] is writes[1], writes


@pytest.mark.asyncio
async def test_teardown_deadline_keeps_voice_in_the_flush_file_with_a_warning(env, monkeypatch, caplog):
    """Named limit: every voice spool write hangs past the adapter teardown deadline. The text
    follow-up B was already spooled by the runner's early sweep and replays; voice A is kept only in
    the history-only shutdown flush file, with a WARNING naming its chat and message id. The shared
    flush serializer keeps text and sender fields, not the media path, so the flushed event is
    checked as well as the file."""
    import json
    import logging

    import gateway.shutdown_flush as shutdown_flush
    from gateway.platforms.base import MessageType

    flushed_events: List[Any] = []
    real_serialise = shutdown_flush._serialise_value

    def _spy(value):
        flushed_events.append(value)
        return real_serialise(value)

    monkeypatch.setattr(shutdown_flush, "_serialise_value", _spy)
    monkeypatch.setenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", "2")
    with caplog.at_level(logging.WARNING, logger="plugins.platforms.telegram.adapter"):
        await _voice_then_parked_follow_up(env, monkeypatch, fail_voice_spool=0, stall_cleanup=False,
                                           hang_spool_s=30)
    records = [json.loads(p.read_text()) for p in (env.home / "gateway" / "restart_followups").glob("*.json")]
    assert [r["text"] for r in records] == ["parked follow-up text"], records
    payloads = [json.loads(p.read_text()) for p in (env.home / "pending_messages").glob("*.json")]
    assert len(payloads) == 1, payloads
    assert len(flushed_events) == 1, flushed_events
    event = flushed_events[0]
    assert event.message_type == MessageType.VOICE and len(event.media_urls) == 1, event
    kept = [r.getMessage() for r in caplog.records if "restart_voice_kept_in_flush" in r.getMessage()]
    assert len(kept) == 1 and f"chat={USER}" in kept[0] and f"message_id={event.message_id}" in kept[0], kept


async def _voice_then_parked_follow_up(env, monkeypatch, *, fail_voice_spool: int, stall_cleanup: bool,
                                       hang_spool_s: float = 0.0):
    """Voice A parked before the model, text follow-up B parked in the chat's pending slot, then a
    full restart: the runner's early sweep spools B, the adapter teardown parks and spools A later.
    ``fail_voice_spool`` voice spool writes fail first; ``stall_cleanup`` keeps A's cancelled turn
    in its cleanup (a hung reaction clear)."""
    from gateway.platforms.base import MessageType
    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier
    real_preserve = GatewayRunner._preserve_followup_across_restart
    failed: List[Any] = []

    async def _parked(self, session_id):
        parked.set()
        await gate.wait()

    async def _fails_first(self, key, ev, pending, *args, **kwargs):
        if hang_spool_s and getattr(ev, "message_type", None) == MessageType.VOICE:
            await asyncio.sleep(hang_spool_s)
        if getattr(ev, "message_type", None) == MessageType.VOICE and len(failed) < fail_voice_spool:
            failed.append(ev)
            return False
        return await real_preserve(self, key, ev, pending, *args, **kwargs)

    async def _stalled_clear(self, chat_id, message_id):
        await asyncio.sleep(6)
        return False

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", _fails_first)
    if stall_cleanup:
        monkeypatch.setattr(TelegramAdapter, "_clear_reactions", _stalled_clear)
    first = await _Boot(env, reactions=stall_cleanup).start()
    first.runner._busy_input_mode = "queue"
    update = env.standin.voice(USER, synthetic_ogg_opus(1100))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    follow = env.standin.dm(USER, "parked follow-up text")
    await _confirmed(env.standin, follow)
    await _wait(lambda: first.adapter._pending_messages, "follow-up parked in the pending slot")
    await first.restart()
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)
    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", real_preserve)
    await _drain_other_tasks()
    return failed


@pytest.mark.asyncio
async def test_failed_voice_spool_write_is_retried_ahead_of_a_parked_follow_up(env, monkeypatch):
    """A's spool write fails once while B already holds the pending slot: A is retried, not dropped,
    and both replay on the next boot, A first."""
    failed = await _voice_then_parked_follow_up(env, monkeypatch, fail_voice_spool=1, stall_cleanup=True)
    assert len(failed) == 1

    second = await _second_boot(env)
    try:
        await _wait(lambda: any("parked follow-up text" in (m or "") for m in env.model_inputs), "follow-up")
        assert len(_transcripts(env)) == 1, env.model_inputs
        joined = "\n".join(m or "" for m in env.model_inputs)
        assert joined.index("synthetic voice note 1100 ms") < joined.index("parked follow-up text"), env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_cross_path_order_early_sweep_b_then_teardown_a_replays_a_first(env, monkeypatch):
    """K130 T4 cross-path order: B is written by the runner's early sweep, A later by the adapter
    teardown, so B's record has the earlier file name. Both replay once, A first (message order)."""
    await _voice_then_parked_follow_up(env, monkeypatch, fail_voice_spool=0, stall_cleanup=False)
    assert len(_spooled(env)) == 2, _spooled(env)   # B (early sweep) then A (teardown), in file order

    second = await _second_boot(env)
    try:
        await _wait(lambda: any("parked follow-up text" in (m or "") for m in env.model_inputs), "follow-up")
        assert len(_transcripts(env)) == 1, env.model_inputs
        joined = "\n".join(m or "" for m in env.model_inputs)
        assert joined.index("synthetic voice note 1100 ms") < joined.index("parked follow-up text"), env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_k130_two_records_of_one_note_replay_each_note_once_in_order(env, monkeypatch):
    """K130 T1 "two": voice A reaches the drain gate during adapter teardown and its spool write
    stalls; voice B finishes downloading meanwhile, parks as the slot head with A merged in, and is
    written too. Two records carry A's audio (A, and B+A); the next boot replays A once and B once,
    A first."""
    from gateway.platforms.base import MessageType
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", "15")
    real_preserve = GatewayRunner._preserve_followup_across_restart
    written: List[tuple] = []
    first = await _Boot(env).start()
    slot = first.adapter._pending_messages

    async def _preserve(self, key, ev, pending, *args, **kwargs):
        if getattr(ev, "message_type", None) == MessageType.VOICE and not written:
            # A's write is in flight: B arrives, downloads, and parks with A merged behind it.
            written.append(("stalled", ev.message_id))
            env.standin.voice(USER, synthetic_ogg_opus(1300))
            await _wait(lambda: any(len(e.media_urls) == 2 for e in slot.values()), "B parked over A",
                        timeout=8)
        ok = await real_preserve(self, key, ev, pending, *args, **kwargs)
        written.append((ev.message_id, list(ev.media_urls), ok))
        return ok

    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", _preserve)
    path = f"voice/voice-{len(env.standin.files) + 1}.oga"
    gate = env.standin.download_hold[path] = threading.Event()
    a_update = env.standin.voice(USER, synthetic_ogg_opus(800))
    await _wait(lambda: path in env.standin.downloads, "A download started")
    await _confirmed(env.standin, a_update)
    restart = asyncio.create_task(first.restart())
    await _wait(lambda: first.runner._draining, "runner draining")
    await asyncio.sleep(0.3)   # past the runner's early sweeps: A reaches the gate during teardown
    gate.set()
    await restart
    monkeypatch.setattr(GatewayRunner, "_preserve_followup_across_restart", real_preserve)
    await _drain_other_tasks()
    ok_voice_writes = [w for w in written if len(w) == 3 and w[2]]
    assert len(ok_voice_writes) >= 2, written   # A alone, and B carrying A's audio
    assert env.model_inputs == [] and env.speech.calls == []

    second = await _second_boot(env)
    try:
        await _wait(lambda: len(env.model_inputs) >= 2, "both notes replayed")
        await second.settle()
        assert len(env.model_inputs) == 2, env.model_inputs
        assert "synthetic voice note 800 ms" in env.model_inputs[0], env.model_inputs
        assert "synthetic voice note 1300 ms" in env.model_inputs[1], env.model_inputs
        assert len(env.speech.calls) == 2, env.speech.calls
        assert _spooled(env) == []
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_same_record_written_twice_replays_once(env, monkeypatch):
    """Two shutdown writers recorded the same note (a duplicate file): one replay."""
    import shutil

    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier

    async def _parked(self, session_id):
        parked.set()
        await gate.wait()

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1000))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    await first.restart()
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)
    await _drain_other_tasks()
    spool = env.home / "gateway" / "restart_followups"
    names = _spooled(env)
    assert names, names
    later = f"{int(names[0].split('-')[0]) + 1_000_000:020d}-dup00000.json"   # written one second later
    shutil.copyfile(spool / names[0], spool / later)
    before = len(env.speech.calls)   # the first boot's teardown may finish STT on the shielded note (#965)
    replayed: List[Any] = []
    real_queue = GatewayRunner._queue_startup_restore_event

    def _queue(self, event, *args, **kwargs):
        replayed.append(event.message_id)
        return real_queue(self, event, *args, **kwargs)

    monkeypatch.setattr(GatewayRunner, "_queue_startup_restore_event", _queue)
    second = await _second_boot(env)
    try:
        # One replay, not two replays of which a later layer happens to swallow one.
        assert len(replayed) == 1, replayed
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
        assert len(env.speech.calls) - before == 1, env.speech.calls
        assert _spooled(env) == []
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_k130_t6_orphan_command_path_does_not_start_a_parked_note(env, monkeypatch):
    """K130 T6: voice A parks at the drain gate; its post-gate cleanup is held while it owns the
    session guard. A same-chat /status takes the active-session inline path and its reply is held.
    A finishes and releases the guard, then /status finishes: the orphan check must repark A, not
    start a new turn task during the drain."""
    from gateway.platforms.base import BasePlatformAdapter, MessageType

    hold_a, hold_status, status_in = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started: List[Any] = []
    real_hook = BasePlatformAdapter._run_processing_hook
    real_inline = BasePlatformAdapter._dispatch_inline_reply
    real_bg = TelegramAdapter._process_message_background

    async def _hook(self, name, *args, **kwargs):
        event = args[0] if args else None
        if name == "on_processing_complete" and getattr(event, "message_type", None) == MessageType.VOICE:
            await hold_a.wait()
        return await real_hook(self, name, *args, **kwargs)

    async def _inline(self, event, **kwargs):
        result = await real_inline(self, event, **kwargs)
        status_in.set()
        await hold_status.wait()
        return result

    async def _bg(self, event, session_key):
        if event.message_type == MessageType.VOICE:
            started.append(event)
        return await real_bg(self, event, session_key)

    monkeypatch.setattr(TelegramAdapter, "_run_processing_hook", _hook)
    monkeypatch.setattr(TelegramAdapter, "_dispatch_inline_reply", _inline)
    monkeypatch.setattr(TelegramAdapter, "_process_message_background", _bg)
    first = await _Boot(env).start()
    adapter = first.adapter
    path = f"voice/voice-{len(env.standin.files) + 1}.oga"
    gate = env.standin.download_hold[path] = threading.Event()
    update = env.standin.voice(USER, synthetic_ogg_opus(700))
    await _wait(lambda: path in env.standin.downloads, "download started")
    await _confirmed(env.standin, update)
    first.runner._draining = True   # draining, adapters still up (the runner's stop sets it first)
    gate.set()
    await _wait(lambda: adapter._pending_messages and adapter._active_sessions, "A parked, guard held")
    key = next(iter(adapter._pending_messages))
    status = env.standin.dm(USER, "/status")
    await _confirmed(env.standin, status)
    await asyncio.wait_for(status_in.wait(), 15)
    hold_a.set()
    await _wait(lambda: key not in adapter._active_sessions, "A released its guard")
    hold_status.set()
    await asyncio.sleep(0.5)
    try:
        assert len(started) == 1, f"a parked note was started again as a turn during the drain: {started}"
        parked = adapter._pending_messages.get(key)
        assert parked is not None and getattr(parked, "_restart_pending", False) is True, parked
        assert key not in adapter._active_sessions and not first.inflight()
        assert env.model_inputs == [] and env.speech.calls == []
    finally:
        hold_a.set()
        hold_status.set()
        await first.restart()
        await _drain_other_tasks()
    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_stalled_reaction_clear_does_not_lose_the_spool(env, monkeypatch):
    """A cancelled turn's reaction clear outlasting the teardown bound must not skip the spool."""
    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier

    async def _parked(self, session_id):
        parked.set()
        await gate.wait()

    async def _stalled_clear(self, chat_id, message_id):
        await asyncio.sleep(6)   # setMessageReaction hanging past the 5 s teardown bound
        return False

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    monkeypatch.setattr(TelegramAdapter, "_clear_reactions", _stalled_clear)
    first = await _Boot(env, reactions=True).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(700))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    await first.restart()
    assert len(_spooled(env)) == 1, _spooled(env)
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)
    await _drain_other_tasks()

    second = await _second_boot(env)
    try:
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_restart_before_model_recovers_audio_file_as_file(env, monkeypatch):
    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier

    async def _parked(self, session_id):
        parked.set()
        await gate.wait()

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    first = await _Boot(env).start()
    update = env.standin.audio_file(USER, synthetic_ogg_opus(800))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    await first.restart()
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)

    second = await _second_boot(env)
    try:
        assert env.speech.calls == []
        assert len(env.model_inputs) == 1 and "audio file attachment" in env.model_inputs[0], env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_explicit_stop_mid_transcription_is_not_replayed_after_restart(env):
    env.speech.hold()
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1200))
    assert await asyncio.to_thread(env.speech.entered.wait, 15)
    await _confirmed(env.standin, update)
    env.standin.dm(USER, "/stop")
    await _wait(lambda: not first.inflight(), "/stop cancelled the turn")
    await first.restart()
    env.speech.release.set()
    await _drain_other_tasks()
    assert _spooled(env) == []

    second = await _second_boot(env)
    try:
        assert _transcripts(env) == [], env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_completed_voice_turn_is_not_replayed_after_restart(env):
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(600))
    await _wait(lambda: env.model_inputs, "model input")
    await _confirmed(env.standin, update)
    await first.settle()
    await first.restart()
    assert _spooled(env) == []
    second = await _second_boot(env)
    try:
        assert len(env.model_inputs) == 1 and len(env.speech.calls) == 1
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_unauthorized_voice_is_neither_transcribed_nor_spooled(env):
    first = await _Boot(env).start()
    stranger = env.standin.voice(STRANGER, synthetic_ogg_opus(600))
    await _confirmed(env.standin, stranger)
    await first.settle()
    await first.restart()
    assert _spooled(env) == []
    second = await _second_boot(env)
    try:
        assert env.model_inputs == [] and env.speech.calls == []
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_transient_download_failure_retries_to_one_transcript(env):
    boot = await _Boot(env).start()
    try:
        data = synthetic_ogg_opus(1000)
        fid = f"voice-{len(env.standin.files) + 1}"
        env.standin.download_faults[f"voice/{fid}.oga"] = [502]
        env.standin.voice(USER, data)
        await _wait(lambda: env.model_inputs, "model input")
        await boot.settle()
        assert env.standin.downloads.count(f"voice/{fid}.oga") == 2, env.standin.downloads
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
    finally:
        await boot.adapter.disconnect()


@pytest.mark.asyncio
async def test_permanent_download_failure_one_visible_error_no_guess(env):
    boot = await _Boot(env).start()
    try:
        fid = f"voice-{len(env.standin.files) + 1}"
        env.standin.download_faults[f"voice/{fid}.oga"] = [404] * 10
        env.standin.voice(USER, synthetic_ogg_opus(1000))
        await _wait(lambda: env.model_inputs, "model input")
        await boot.settle()
        assert env.speech.calls == [], "nothing was downloaded, so nothing may be transcribed"
        assert len(env.model_inputs) == 1 and "could not be downloaded" in env.model_inputs[0], env.model_inputs
        assert not _transcripts(env)
        errors = [t for t in env.standin.chat_texts(USER) if "ack" != t.strip()]
        assert len(errors) == 1, env.standin.chat_texts(USER)
    finally:
        await boot.adapter.disconnect()


@pytest.mark.asyncio
async def test_speech_service_still_starting_after_restart_is_retried_once(env, monkeypatch):
    """Restart before STT; on the next boot the speech service answers 503 once (still loading)."""
    from gateway.run import GatewayRunner

    gate, parked = asyncio.Event(), asyncio.Event()
    original = GatewayRunner._await_voice_persist_barrier

    async def _parked(self, session_id):
        parked.set()
        await gate.wait()

    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", _parked)
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1000))
    await asyncio.wait_for(parked.wait(), 15)
    await _confirmed(env.standin, update)
    await first.restart()
    monkeypatch.setattr(GatewayRunner, "_await_voice_persist_barrier", original)
    # The first boot's teardown may finish STT on the shielded note (#965); count this boot only.
    before = len(env.speech.calls)

    env.speech.fail_with = ["speech service unavailable (HTTP 503): model is still loading"]
    second = await _second_boot(env)
    try:
        calls = env.speech.calls[before:]
        assert len(calls) == 2 and len(set(env.speech.calls)) == 1, env.speech.calls
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, env.model_inputs
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_speech_failure_gives_one_terminal_note_and_no_guess(env):
    boot = await _Boot(env).start()
    try:
        env.speech.fail_with = ["speech stub: invalid audio data"] * 5
        env.standin.voice(USER, synthetic_ogg_opus(1000))
        await _wait(lambda: env.model_inputs, "model input")
        await boot.settle()
        assert not _transcripts(env)
        assert len(env.model_inputs) == 1 and "could not be transcribed" in env.model_inputs[0], env.model_inputs
        assert env.standin.chat_texts(USER) == ["ack"], "the model's reply is the only message the user sees"
    finally:
        await boot.adapter.disconnect()
