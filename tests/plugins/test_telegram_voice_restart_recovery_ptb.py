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

    def audio_file(self, user_id: int, data: bytes, name: str = "memo.ogg") -> Dict[str, Any]:
        return self._media(user_id, "audio", data, ".ogg", duration=1, mime_type="audio/ogg", file_name=name)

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
        del runner._handle_message_with_agent   # real turn entry; only the model is stubbed
        store = SessionStore(sessions_dir=env.home / "sessions", config=GatewayConfig())
        db = store._db
        runner.session_store, runner._session_db = store, db

        async def _model(**kwargs):
            env.model_inputs.append(kwargs.get("message"))
            db.append_message(session_id=kwargs["session_id"], role="user",
                              content=kwargs.get("persist_user_message") or kwargs.get("message"),
                              platform_message_id=kwargs.get("inbound_message_id"))
            return {"final_response": "ack", "messages": [], "api_calls": 1}

        runner._run_agent = _model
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

    async def crash(self):
        """The restart: every in-flight gateway task of this boot is cancelled, then polling stops."""
        for t in self.inflight():
            t.cancel()
        await asyncio.gather(*self.inflight(), return_exceptions=True)
        await self.adapter.disconnect()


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
        yield SimpleNamespace(home=tmp_path, speech=speech, standin=standin, model_inputs=[])
    finally:
        speech.release.set()
        standin.stop()


def _transcripts(env) -> List[str]:
    return [m for m in env.model_inputs if m and "synthetic voice note" in m]


# ── tests ────────────────────────────────────────────────────────────────────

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
async def test_restart_mid_transcription_recovers_one_transcript(env):
    env.speech.hold()
    first = await _Boot(env).start()
    update = env.standin.voice(USER, synthetic_ogg_opus(1200))
    assert await asyncio.to_thread(env.speech.entered.wait, 15), "STT never started"
    await _confirmed(env.standin, update)
    assert env.model_inputs == []
    await first.crash()
    env.speech.release.set()
    await _drain_other_tasks()

    second = await _Boot(env).start()
    try:
        await asyncio.sleep(1.0)
        await second.settle()
        await _drain_other_tasks()
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, (
            f"model inputs {env.model_inputs}; speech calls {env.speech.calls}")
    finally:
        await second.adapter.disconnect()


@pytest.mark.asyncio
async def test_restart_after_download_before_transcription_recovers_one_transcript(env):
    first = await _Boot(env).start()
    gate = threading.Event()
    update = env.standin.voice(USER, synthetic_ogg_opus(1000))
    # Hold the adapter between "file fetched" and the gateway hand-off: block the cache write.
    path = env.standin.file_path_of(update)
    env.standin.download_hold[path] = gate
    await _wait(lambda: path in env.standin.downloads, "download started")
    await _confirmed(env.standin, update)
    for t in [t for t in asyncio.all_tasks() if "process_update" in repr(t.get_coro())]:
        t.cancel()
    gate.set()
    await first.crash()
    await _drain_other_tasks()

    second = await _Boot(env).start()
    try:
        await asyncio.sleep(1.0)
        await second.settle()
        await _drain_other_tasks()
        assert _transcripts(env) == env.model_inputs and len(env.model_inputs) == 1, (
            f"model inputs {env.model_inputs}; speech calls {env.speech.calls}")
    finally:
        await second.adapter.disconnect()
