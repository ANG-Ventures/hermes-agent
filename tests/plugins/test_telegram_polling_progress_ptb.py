"""Integration coverage for polling progress against the installed PTB runtime."""

import asyncio
import importlib
import sys

import pytest


def _evict_mocked_telegram() -> None:
    """Remove MagicMock stand-ins other tests install as ``telegram``.

    ~29 gateway unit-test files register a ``MagicMock`` under the ``telegram``
    module names (via ``sys.modules.setdefault``) so they can exercise the
    adapter without PTB installed. That is polite among *those* tests, but in a
    combined run any of them executing first poisons this file: with a mock
    resident, ``pytest.importorskip("telegram")`` finds a module object,
    "succeeds", and every ``from telegram... import`` below silently yields
    MagicMock attributes — this real-runtime suite then fails with
    ``TypeError: object MagicMock can't be used in 'await' expression`` while
    passing in isolation. The mocks are recognizable: a real package carries
    ``__file__``; the MagicMock does not (its ``__file__`` is itself a mock,
    not a str). Evict those entries so the imports below load the real PTB, and
    reload the adapter module in case it was first imported with mock bindings.
    """
    poisoned = [
        name for name in list(sys.modules)
        if (name == "telegram" or name.startswith("telegram."))
        and not isinstance(getattr(sys.modules[name], "__file__", None), str)
    ]
    if not poisoned:
        return
    for name in poisoned:
        del sys.modules[name]
    # The adapter module may have bound the mock's symbols at its own import
    # time (module-level `from telegram.ext import ...` fallback machinery).
    # Reload it so its globals rebind against the real package.
    adapter_mod = sys.modules.get("plugins.platforms.telegram.adapter")
    if adapter_mod is not None:
        importlib.reload(adapter_mod)


_evict_mocked_telegram()
pytest.importorskip("telegram", reason="python-telegram-bot not installed")
from telegram.error import Conflict, TelegramError
from telegram.request import BaseRequest

from gateway.config import PlatformConfig
from plugins.platforms.telegram import adapter as tg_adapter
from plugins.platforms.telegram.adapter import TelegramAdapter


class _GeneralRequest(BaseRequest):
    @property
    def read_timeout(self):
        return 10

    async def initialize(self):
        return None

    async def shutdown(self):
        return None

    async def do_request(self, url, method, request_data=None, **_kwargs):
        if url.endswith("/getMe"):
            return (
                200,
                b'{"ok":true,"result":{"id":1,"is_bot":true,'
                b'"first_name":"Test","username":"test_bot"}}',
            )
        return 200, b'{"ok":true,"result":true}'


class _GetUpdatesRequest(BaseRequest):
    def __init__(self):
        self.initial_conflict_sent = False
        self.replacement_enabled = False
        self.replacement_progress_sent = False
        self.cleanup_calls = 0
        self.block = asyncio.Event()

    @property
    def read_timeout(self):
        return 10

    async def initialize(self):
        return None

    async def shutdown(self):
        return None

    async def do_request(self, url, method, request_data=None, **_kwargs):
        parameters = request_data.parameters if request_data is not None else {}
        timeout = parameters.get("timeout")
        timeout_seconds = (
            timeout.total_seconds() if hasattr(timeout, "total_seconds") else timeout
        )
        if timeout_seconds == 0:
            self.cleanup_calls += 1
            return 200, b'{"ok":true,"result":[]}'
        if not self.initial_conflict_sent:
            self.initial_conflict_sent = True
            return (
                409,
                b'{"ok":false,"error_code":409,'
                b'"description":"Conflict: another getUpdates request"}',
            )
        if self.replacement_enabled and not self.replacement_progress_sent:
            self.replacement_progress_sent = True
            return 200, b'{"ok":true,"result":[]}'
        await self.block.wait()
        return 200, b'{"ok":true,"result":[]}'


class _EnvelopeRequest(BaseRequest):
    def __init__(self, payload):
        self.payload = payload

    @property
    def read_timeout(self):
        return 10

    async def initialize(self):
        return None

    async def shutdown(self):
        return None

    async def do_request(self, url, method, request_data=None, **_kwargs):
        return 200, self.payload


class _SlottedEnvelopeRequest(BaseRequest):
    """A getUpdates request with no instance ``__dict__``.

    Reproduces PTB's real HTTPXRequest shape on Python 3.13, where every
    class in the MRO defines ``__slots__`` and instances therefore reject an
    instance-attribute ``do_request`` monkey-patch as "read-only" (#64482).
    ``__slots__`` names the payload so the double needs no ``__dict__``.
    """

    __slots__ = ("_payload",)

    def __init__(self, payload):
        self._payload = payload

    @property
    def read_timeout(self):
        return 10

    async def initialize(self):
        return None

    async def shutdown(self):
        return None

    async def do_request(self, url, method, request_data=None, **_kwargs):
        return 200, self._payload


async def _cancel_task(task):
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)




@pytest.mark.asyncio
async def test_real_base_request_bom_rejected_by_ptb_cannot_record_progress():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    generation, progress = adapter._begin_polling_generation()
    adapter._polling_network_error_count = 4
    adapter._polling_conflict_count = 3
    request = adapter._instrument_polling_request(
        _EnvelopeRequest(b'\xef\xbb\xbf{"ok":true,"result":[]}')
    )
    context_token = tg_adapter._POLLING_GENERATION_CONTEXT.set(generation)

    try:
        with pytest.raises(TelegramError, match="Invalid server response"):
            await request.post("https://api.telegram.org/bot-token/getUpdates")
    finally:
        tg_adapter._POLLING_GENERATION_CONTEXT.reset(context_token)

    assert not progress.is_set()
    assert adapter._polling_network_error_count == 4
    assert adapter._polling_conflict_count == 3
    assert adapter._send_path_degraded is True


@pytest.mark.asyncio
async def test_real_base_request_ptb_replacement_decode_records_progress():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    generation, progress = adapter._begin_polling_generation()
    adapter._polling_network_error_count = 4
    adapter._polling_conflict_count = 3
    request = adapter._instrument_polling_request(
        _EnvelopeRequest(b'{"ok":true,"result":[],"note":"\xff"}')
    )
    context_token = tg_adapter._POLLING_GENERATION_CONTEXT.set(generation)

    try:
        result = await request.post("https://api.telegram.org/bot-token/getUpdates")
    finally:
        tg_adapter._POLLING_GENERATION_CONTEXT.reset(context_token)

    assert result == []
    assert progress.is_set()
    assert adapter._polling_network_error_count == 0
    # One success opens the conflict quiet window; the episode ends only once it elapses.
    assert adapter._polling_conflict_count == 3
    assert adapter._polling_conflict_quiet_since is not None
    assert adapter._send_path_degraded is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "missing_result"),
    [
        (b'{"ok":false,"result":[]}', False),
        (b'{"ok":true}', True),
    ],
)
async def test_real_base_request_unsuccessful_200_envelope_cannot_record_progress(
    payload, missing_result
):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    generation, progress = adapter._begin_polling_generation()
    adapter._polling_network_error_count = 4
    adapter._polling_conflict_count = 3
    request = adapter._instrument_polling_request(_EnvelopeRequest(payload))
    context_token = tg_adapter._POLLING_GENERATION_CONTEXT.set(generation)

    try:
        if missing_result:
            with pytest.raises(KeyError, match="result"):
                await request.post("https://api.telegram.org/bot-token/getUpdates")
        else:
            assert await request.post(
                "https://api.telegram.org/bot-token/getUpdates"
            ) == []
    finally:
        tg_adapter._POLLING_GENERATION_CONTEXT.reset(context_token)

    assert not progress.is_set()
    assert adapter._polling_network_error_count == 4
    assert adapter._polling_conflict_count == 3
    assert adapter._send_path_degraded is True


@pytest.mark.asyncio
async def test_real_base_request_valid_success_envelope_records_progress():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    generation, progress = adapter._begin_polling_generation()
    adapter._polling_network_error_count = 4
    adapter._polling_conflict_count = 3
    request = adapter._instrument_polling_request(
        _EnvelopeRequest(b'{"ok":true,"result":[]}')
    )
    context_token = tg_adapter._POLLING_GENERATION_CONTEXT.set(generation)

    try:
        result = await request.post(
            "https://api.telegram.org/bot-token/getUpdates"
        )
        assert result == []
        assert progress.is_set()
        assert adapter._polling_network_error_count == 0
        assert adapter._polling_conflict_count == 3
        assert adapter._send_path_degraded is False

        # Successful polling for a full quiet window ends the conflict episode.
        adapter._polling_conflict_quiet_since -= tg_adapter._POLLING_CONFLICT_QUIET_PERIOD
        assert await request.post("https://api.telegram.org/bot-token/getUpdates") == []
    finally:
        tg_adapter._POLLING_GENERATION_CONTEXT.reset(context_token)

    assert adapter._polling_conflict_count == 0
    assert adapter._polling_conflict_quiet_since is None




@pytest.mark.asyncio
async def test_real_ptb_stop_cleanup_cannot_heal_recovery_generation():
    assert tg_adapter.TELEGRAM_AVAILABLE is True
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    polling_request = _GetUpdatesRequest()
    app = (
        tg_adapter.Application.builder()
        .token("123456:test-token")
        .request(_GeneralRequest())
        .get_updates_request(adapter._instrument_polling_request(polling_request))
        .build()
    )
    adapter._app = app
    adapter._polling_network_error_count = 4
    adapter._polling_conflict_count = 3
    callback_called = asyncio.Event()
    recovery_task = None

    async def stop_for_recovery():
        await app.updater.stop()

    def schedule_recovery(error):
        nonlocal recovery_task
        assert isinstance(error, Conflict)
        recovery_task = asyncio.create_task(stop_for_recovery())
        callback_called.set()

    await app.initialize()
    try:
        await adapter._start_polling_once(
            app,
            drop_pending_updates=False,
            error_callback=schedule_recovery,
        )
        generation = adapter._polling_generation
        progress = adapter._polling_progress_event
        await asyncio.wait_for(callback_called.wait(), timeout=2)
        await asyncio.wait_for(recovery_task, timeout=3)

        assert polling_request.cleanup_calls == 1
        assert not progress.is_set()
        assert adapter._polling_network_error_count == 4
        assert adapter._polling_conflict_count == 3
        assert adapter._send_path_degraded is True

        polling_request.replacement_enabled = True
        await adapter._start_polling_once(
            app,
            drop_pending_updates=False,
            error_callback=schedule_recovery,
        )
        replacement_generation = adapter._polling_generation
        replacement_progress = adapter._polling_progress_event
        await asyncio.wait_for(replacement_progress.wait(), timeout=2)

        assert replacement_generation == generation + 1
        assert adapter._polling_network_error_count == 0
        assert adapter._polling_conflict_count == 3
        assert adapter._polling_conflict_quiet_since is not None
        assert adapter._send_path_degraded is False
    finally:
        polling_request.block.set()
        if app.updater.running:
            await app.updater.stop()
        await _cancel_task(adapter._polling_progress_verifier_task)
        await app.shutdown()


@pytest.mark.asyncio
async def test_network_recovery_stop_skips_read_receipt_without_refetch_warning(caplog):
    """The skipped read receipt must not make PTB warn that fetched updates may be fetched again:
    the same Updater resumes from its offset (#131783)."""
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    polling_request = _GetUpdatesRequest()
    polling_request.initial_conflict_sent = polling_request.replacement_enabled = True
    app = (
        tg_adapter.Application.builder()
        .token("123456:test-token")
        .request(_GeneralRequest())
        .get_updates_request(adapter._instrument_polling_request(polling_request))
        .build()
    )
    adapter._app = app
    await app.initialize()
    try:
        await adapter._start_polling_once(app, drop_pending_updates=False, error_callback=lambda _e: None)
        await asyncio.wait_for(adapter._polling_progress_event.wait(), timeout=2)
        polling_request.block.set()
        with caplog.at_level("WARNING", logger="telegram.ext.Updater"):
            assert await adapter._stop_updater_or_go_fatal(
                app, "network-recovery", skip_read_receipt_cleanup=True
            )
        assert polling_request.cleanup_calls == 0
        assert not app.updater.running
        assert not [r for r in caplog.records if r.name == "telegram.ext.Updater"]
    finally:
        polling_request.block.set()
        if app.updater.running:
            await app.updater.stop()
        await _cancel_task(adapter._polling_progress_verifier_task)
        await app.shutdown()


class _LongPollRequest(_EnvelopeRequest):
    """Records the long-poll time each getUpdates asked for; only a short poll is answered at once."""

    def __init__(self):
        super().__init__(b'{"ok":true,"result":[]}')
        self.asked, self.second_poll = [], asyncio.Event()

    async def do_request(self, url, method, request_data=None, **_kwargs):
        self.asked.append(request_data.json_parameters["timeout"])
        if len(self.asked) > 1:
            self.second_poll.set()
            await asyncio.Event().wait()  # an idle bot's long poll
        if self.asked[-1] != "0":
            await asyncio.Event().wait()
        return 200, self.payload


@pytest.mark.asyncio
async def test_cold_start_is_ready_without_waiting_out_a_long_poll():
    """An idle bot answers the library's 10 s long poll after 10 s, and every gateway start waited for it."""
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123456:test-token"))
    polling_request = _LongPollRequest()
    app = adapter._app = (
        tg_adapter.Application.builder()
        .token("123456:test-token")
        .request(_GeneralRequest())
        .get_updates_request(adapter._instrument_polling_request(polling_request))
        .build()
    )
    await app.initialize()
    try:
        assert await asyncio.wait_for(adapter._start_polling_resilient(
            drop_pending_updates=False, error_callback=None, require_progress=True), timeout=5)
        await asyncio.wait_for(polling_request.second_poll.wait(), timeout=5)
        assert polling_request.asked == ["0", "10"]
    finally:
        await adapter._stop_updater_or_go_fatal(app, "test", skip_read_receipt_cleanup=True)
        await app.shutdown()
