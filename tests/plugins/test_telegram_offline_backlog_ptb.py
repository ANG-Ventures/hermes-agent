"""Telegram updates sent while the gateway was offline survive a restart and a 409 conflict retry.

Drives the real adapter through python-telegram-bot's own HTTP stack against the local Bot API
stand-in (``tests/fakes/platforms/telegram_standin.py``). All data is synthetic.

Contract:

* A cold boot preserves Telegram's queued updates unless ``extra.drop_pending_on_cold_boot`` is
  explicitly true (the opt-out). Offline text and voice from an authorized user are delivered.
* A 409 conflict retry never discards the queue (it used to restart with ``drop_pending_updates``).
* A backlog command (dated before the polling session started) is not executed; a backlog message
  older than ``extra.pending_message_max_age_seconds`` is not delivered. Live updates are untouched.
* Authorization and group gating still apply to backlog updates, and a redelivered update that was
  already handled is not delivered twice.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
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
from gateway.config import PlatformConfig  # noqa: E402
from gateway.platforms.base import MessageType  # noqa: E402
from plugins.platforms.telegram.adapter import TelegramAdapter  # noqa: E402
from tests.fakes.platforms.telegram_standin import TelegramStandin  # noqa: E402

USER = 111
STRANGER = 222
GROUP = -1001234567890


class _QueueStandin(TelegramStandin):
    """Stand-in that models ``deleteWebhook(drop_pending_updates=true)`` and backdated messages."""

    def _m_deleteWebhook(self, p: Dict[str, Any]) -> bool:
        if p.get("drop_pending_updates") in (True, "true", "True", 1, "1"):
            with self._lock:
                self._updates.clear()
        return True

    def backdated(self, chat: Dict[str, Any], user_id: int, age_s: float, **fields: Any) -> Dict[str, Any]:
        self.chats[str(chat["id"])] = chat
        update = {"update_id": next(self._update_ids),
                  "message": {"message_id": next(self._inbound_ids), "date": int(time.time() - age_s),
                              "chat": chat, "from": self._user(user_id), **fields}}
        self._push(update)
        return update

    def dm_at(self, user_id: int, age_s: float, text: str, **fields: Any) -> Dict[str, Any]:
        chat = {"id": int(user_id), "type": "private", "first_name": "Tester"}
        if text.startswith("/"):
            fields.setdefault("entities", [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}])
        return self.backdated(chat, user_id, age_s, text=text, **fields)

    def voice_at(self, user_id: int, age_s: float) -> Dict[str, Any]:
        fid = f"voice-{len(self.files) + 1}"
        self.files[fid] = b"OggS-synthetic-voice"
        self.file_paths[fid] = f"voice/{fid}.oga"
        chat = {"id": int(user_id), "type": "private", "first_name": "Tester"}
        return self.backdated(chat, user_id, age_s, voice={
            "file_id": fid, "file_unique_id": f"u-{fid}", "duration": 2, "mime_type": "audio/ogg",
            "file_size": len(self.files[fid])})

    def group_at(self, user_id: int, age_s: float, text: str) -> Dict[str, Any]:
        chat = {"id": GROUP, "type": "supergroup", "title": "Standin Group"}
        return self.backdated(chat, user_id, age_s, text=text)

    def pending(self) -> int:
        with self._lock:
            return len(self._updates)

    conflicts = 0  # getUpdates calls left to answer with 409 (another poller holds the session)

    async def _api(self, request):
        from aiohttp import web

        if request.match_info.get("method") == "getUpdates" and self.conflicts > 0:
            self.conflicts -= 1
            self.record("getUpdates", {}, None, faulted=True)
            return web.json_response({"ok": False, "error_code": 409, "description":
                                      "Conflict: terminated by other getUpdates request"}, status=409)
        return await super()._api(request)


@pytest.fixture
def standin():
    server = _QueueStandin()
    server.start()
    try:
        yield server
    finally:
        server.stop()


async def _wait(pred, what: str, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)


@pytest.fixture(autouse=True)
def _fresh_process_cutoffs(monkeypatch):
    import plugins.platforms.telegram.adapter as mod

    monkeypatch.setattr(mod, "_PROCESS_COLD_BOOT_CUTOFFS", {}, raising=False)


def _adapter_for(standin: _QueueStandin, monkeypatch, **extra: Any):
    monkeypatch.setenv("HERMES_TELEGRAM_DISABLE_FALLBACK_IPS", "1")
    monkeypatch.setenv("HERMES_TELEGRAM_TEXT_BATCH_DELAY_SECONDS", "0")
    monkeypatch.setenv("HERMES_TELEGRAM_TEXT_BATCH_SPLIT_DELAY_SECONDS", "0")
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token=standin.token, extra={
        "base_url": standin.api_base, "base_file_url": standin.file_base,
        "allow_from": [str(USER)], "group_allow_from": [str(USER)], "require_mention": True, **extra}))
    events: List[Any] = []

    async def _accept(event):  # the gateway taking ownership, without running an agent
        adapter._accept_update()
        events.append(event)

    adapter.handle_message = _accept
    return adapter, events


async def _connect(standin: _QueueStandin, monkeypatch, *, is_reconnect: bool = False, **extra: Any):
    adapter, events = _adapter_for(standin, monkeypatch, **extra)
    assert await adapter.connect(is_reconnect=is_reconnect) is True
    return adapter, events


def _texts(events) -> List[str]:
    """A text and the voice right after it are ONE voice turn that carries the text (telegram_text_photo_pairing)."""
    return [e.text or "" for e in events]


async def _past_cutoff_second(adapter) -> None:
    """Telegram dates are whole seconds: a command dated in the cutoff's own second is treated as backlog.
    Live-phase commands are sent from the next second on."""
    start = adapter._backlog_cutoff or time.time()
    await _wait(lambda: time.time() >= int(start) + 1, "cutoff second passed")


async def _drained(standin: _QueueStandin, n_updates: int) -> None:
    """Every queued update has been offset-confirmed (Telegram forgot it)."""
    await _wait(lambda: standin.pending() == 0 and len(standin.calls_of("getUpdates")) >= n_updates,
                "backlog confirmed")


@pytest.mark.asyncio
async def test_cold_boot_delivers_offline_text_and_voice_and_skips_stale(standin, monkeypatch):
    standin.dm_at(USER, 300, "offline question")
    standin.voice_at(USER, 240)
    standin.dm_at(USER, 120, "/restart")  # a command typed while offline: never re-executed
    standin.dm_at(STRANGER, 200, "offline from a stranger")
    standin.group_at(USER, 180, "group chatter without mention")
    standin.dm_at(USER, 13 * 3600, "too old to answer")  # past pending_message_max_age_seconds

    adapter, events = await _connect(standin, monkeypatch)
    try:
        await _wait(lambda: len(events) >= 1, "offline text + voice delivered")
        await _drained(standin, 2)
        await _past_cutoff_second(adapter)
        standin.dm_at(USER, 0, "/status")  # live command after boot: runs normally
        await _wait(lambda: any(t.startswith("/status") for t in _texts(events)), "live command")
        await asyncio.sleep(0.3)

        texts = _texts(events)
        assert "offline question" in texts
        assert [e.message_type for e in events].count(MessageType.VOICE) == 1
        assert not any(t.startswith("/restart") for t in texts)
        assert "offline from a stranger" not in texts
        assert "group chatter without mention" not in texts
        assert "too old to answer" not in texts
        assert len(events) == 2, texts
        assert [c.params.get("drop_pending_updates") for c in standin.calls_of("deleteWebhook")
                ] and not any(c.params.get("drop_pending_updates") in (True, "true")
                              for c in standin.calls_of("deleteWebhook"))
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_explicit_opt_out_drops_the_offline_queue(standin, monkeypatch):
    standin.dm_at(USER, 300, "offline question")
    standin.voice_at(USER, 240)

    adapter, events = await _connect(standin, monkeypatch, drop_pending_on_cold_boot=True)
    try:
        await _wait(lambda: standin.calls_of("getUpdates"), "polling started")
        standin.dm_at(USER, 0, "live after boot")
        await _wait(lambda: "live after boot" in _texts(events), "live message")
        await asyncio.sleep(0.3)
        assert _texts(events) == ["live after boot"]
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_conflict_retry_preserves_queue_without_duplicates_or_stale_commands(standin, monkeypatch):
    real_sleep = asyncio.sleep

    async def _short_sleep(delay, *a, **kw):  # collapse the 15-55 s conflict backoff only
        return await real_sleep(0 if delay >= 10 else delay, *a, **kw)

    adapter, events = await _connect(standin, monkeypatch)
    try:
        first = standin.dm_at(USER, 0, "before the conflict")
        await _wait(lambda: "before the conflict" in _texts(events), "first live message")
        await _drained(standin, 1)

        # Another poller took the session: our updater is stopped while the zombie expires.
        monkeypatch.setattr(asyncio, "sleep", _short_sleep)
        orig_stop = adapter._stop_updater_or_go_fatal
        overlap = {}

        async def _stop_then_queue(*a, **kw):
            stopped = await orig_stop(*a, **kw)
            if not overlap:  # messages that arrive while nobody polls
                overlap["text"] = standin.dm_at(USER, 30, "sent during the conflict")
                overlap["cmd"] = standin.dm_at(USER, 25, "/stop")
                standin.redeliver(first)  # the lost-ack overlap: Telegram serves it again
            return stopped

        monkeypatch.setattr(adapter, "_stop_updater_or_go_fatal", _stop_then_queue)
        conflict = type("Conflict", (Exception,), {})
        await adapter._handle_polling_conflict(conflict("Conflict: terminated by other getUpdates request"))
        monkeypatch.setattr(asyncio, "sleep", real_sleep)
        assert overlap, "the conflict path never stopped the updater"

        await _wait(lambda: "sent during the conflict" in _texts(events), "conflict-window message")
        await _drained(standin, 1)
        await asyncio.sleep(0.3)

        texts = _texts(events)
        assert texts.count("before the conflict") == 1, texts
        assert texts.count("sent during the conflict") == 1, texts
        assert not any(t.startswith("/stop") for t in texts), texts
        assert not adapter.has_fatal_error
        assert not any(c.params.get("drop_pending_updates") in (True, "true")
                       for c in standin.calls_of("deleteWebhook"))
    finally:
        await adapter.disconnect()


def _ids(updates) -> set:
    return {u["update_id"] for u in updates}


@pytest.mark.asyncio
async def test_native_plugin_handlers_and_strangers_see_only_live_commands(standin, monkeypatch):
    """Real PTB dispatch, fresh and old on both sides: a plugin's native handlers (group -1, hoisted ahead
    of core, and group 5) never run an offline command, including the DM ``restart gateway`` alias;
    strangers get nothing either way; authorized offline text and voice are delivered."""
    from types import SimpleNamespace

    from telegram.ext import CommandHandler, MessageHandler, filters

    native: List[int] = []

    async def _native(update, context):
        native.append(update.update_id)

    def factory(app, owner):
        app.add_handler(CommandHandler("ping", _native), group=-1)
        app.add_handler(MessageHandler(filters.Regex(r"^restart gateway$"), _native), group=5)

    manager = SimpleNamespace(get_platform_handler_factories=lambda platform: [(factory, "native-test")])
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager", lambda: manager)

    old = [standin.dm_at(USER, 100, "/ping"), standin.dm_at(USER, 90, "restart gateway"),
           standin.dm_at(STRANGER, 80, "/ping"), standin.dm_at(STRANGER, 70, "restart gateway")]
    standin.dm_at(STRANGER, 60, "stranger offline text")
    standin.dm_at(USER, 50, "offline text")
    standin.voice_at(USER, 40)

    adapter, events = await _connect(standin, monkeypatch)
    try:
        await _wait(lambda: len(events) >= 1, "offline text + voice")
        assert type(adapter._app.handlers[-1][0]).__name__ == "CommandHandler"  # hoisted ahead of the core observer
        await _drained(standin, 1)
        await _past_cutoff_second(adapter)
        fresh = [standin.dm_at(USER, 0, "/ping"), standin.dm_at(USER, 0, "restart gateway"),
                 standin.dm_at(STRANGER, 0, "/ping"), standin.dm_at(STRANGER, 0, "restart gateway")]
        standin.dm_at(STRANGER, 0, "stranger live text")
        await _wait(lambda: set(native) >= _ids(fresh), "live native dispatch")
        await _wait(lambda: "restart gateway" in _texts(events), "live alias delivered")
        await asyncio.sleep(0.3)

        assert not set(native) & _ids(old), native            # no offline command reached a native handler
        assert set(native) == _ids(fresh), native            # native handlers own their own authorization
        texts = _texts(events)
        assert "offline text" in texts and [e.message_type for e in events].count(MessageType.VOICE) == 1
        assert texts.count("restart gateway") == 1, texts        # the live one only
        assert not any("stranger" in t for t in texts), texts    # unauthorized: neither old nor fresh
        assert not adapter._fetch_cutoffs                         # every fetch record consumed
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_startup_conflict_then_fresh_watcher_adapter_keeps_offline_policy(standin, monkeypatch):
    """A 409 on the cold boot's first polls: the reconnect watcher's fresh adapter (is_reconnect=True)
    delivers offline text and voice but never runs the offline commands that cold boot left queued."""
    real_sleep = asyncio.sleep

    async def _short_sleep(delay, *a, **kw):
        return await real_sleep(0 if delay >= 10 else delay, *a, **kw)

    standin.dm_at(USER, 120, "/restart")
    standin.dm_at(USER, 110, "restart gateway")
    standin.dm_at(USER, 100, "offline text")
    standin.voice_at(USER, 90)
    standin.conflicts = 1000

    cold, cold_events = _adapter_for(standin, monkeypatch)
    monkeypatch.setattr(asyncio, "sleep", _short_sleep)
    try:
        await cold.connect()
        await _wait(lambda: len(standin.calls_of("getUpdates")) >= 2, "cold boot polled into the conflict")
    finally:
        await cold.disconnect()
        monkeypatch.setattr(asyncio, "sleep", real_sleep)
    assert cold_events == [] and standin.pending() == 4

    standin.conflicts = 0
    fresh, events = await _connect(standin, monkeypatch, is_reconnect=True)
    try:
        await _wait(lambda: len(events) >= 1, "offline text + voice on the watcher adapter")
        await _drained(standin, 1)
        await _past_cutoff_second(fresh)
        standin.dm_at(USER, 0, "/status")
        await _wait(lambda: "/status" in _texts(events), "live command")
        await asyncio.sleep(0.3)
        texts = _texts(events)
        assert "offline text" in texts and [e.message_type for e in events].count(MessageType.VOICE) == 1
        assert not any(t.startswith("/restart") or t == "restart gateway" for t in texts), texts
        assert len(events) == 2, texts
    finally:
        await fresh.disconnect()
