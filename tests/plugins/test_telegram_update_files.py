"""The Telegram side of ``extra.keep_updates_until_answered`` through real PTB dispatch: which updates are written,
what is dispatched again after a kill, and that no buffer of the adapter is taken for an answer."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("telegram")
from telegram import PhotoSize, Update

from gateway.drain_notice import SETTLE_POLL_S, kept
from gateway.session import build_session_key
from tests.plugins.test_telegram_update_admission import connected, update
from tests.waiting import async_wait_until

SWITCH = {"keep_updates_until_answered": True}


class _Runner(SimpleNamespace):
    """What the care of the files asks a gateway: here every chat is idle and nothing was answered."""

    def __init__(self):
        super().__init__(_startup_restore_queue=[], _draining=False, _startup_restore_in_progress=True,
                         session_store=SimpleNamespace(lookup_by_session_key=lambda route: None))

    def _session_key_for_source(self, source):
        return build_session_key(source)

    def _retain_background_task(self, task):
        return task

    def _is_session_running(self, route):
        return False

    def _overflow_queue(self, route):
        return ()

    def _holds_unreleased_turn_lease(self, route):
        return False

    def _adapter_for_source(self, source):
        return None


def _raw(uid, **kw):
    return update(None, uid, **kw).to_dict()


async def _open(adapter):
    adapter.gateway_runner = _Runner()
    await adapter._open_update_files()
    return adapter._update_files


async def _fetch(adapter, *raw):
    """A getUpdates answer passes the instrumented request, then PTB dispatches it."""
    await adapter._keep_fetched(list(raw))


def _on_disk(adapter):
    return sorted(int(p.name.split(".")[0].split("-")[2]) for p in adapter._update_files.directory.glob("*.json"))


async def _flushed(adapter):
    await asyncio.gather(*adapter._pending_text_batch_tasks.values(), *adapter._pending_photo_batch_tasks.values())


@pytest.mark.asyncio
async def test_off_by_default_and_without_a_gateway(monkeypatch):
    async with connected(monkeypatch) as (adapter, _app, _delivered):
        assert await _open(adapter) is None
        await _fetch(adapter, _raw(1))  # nothing to do, nothing to raise
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, _delivered):
        await adapter._open_update_files()  # the fabric connector owns this one
        assert adapter._update_files is None


@pytest.mark.asyncio
async def test_the_answer_is_on_disk_before_the_library_has_it(monkeypatch):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, _delivered):
        await _open(adapter)
        body = json.dumps({"ok": True, "result": [_raw(1), _raw(2)]}).encode()

        class _Request:
            async def do_request(self, *args, **kwargs):
                return 200, body

            @staticmethod
            def parse_json_payload(payload):
                return json.loads(payload)

        from plugins.platforms.telegram.adapter import _POLLING_GENERATION_CONTEXT
        token = _POLLING_GENERATION_CONTEXT.set(1)
        try:
            assert await adapter._instrument_polling_request(_Request()).do_request() == (200, body)
        finally:
            _POLLING_GENERATION_CONTEXT.reset(token)
        assert _on_disk(adapter) == [1, 2]


@pytest.mark.asyncio
async def test_a_message_in_the_debounce_keeps_its_file_and_its_event_names_it(monkeypatch):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, delivered):
        await _open(adapter)
        adapter._text_batch_delay_seconds = adapter._TEXT_BATCH_FAST_DELAY_S = SETTLE_POLL_S * 4
        await _fetch(adapter, _raw(1), _raw(2, text="more"))
        await app.process_update(update(app.bot, 1))
        await app.process_update(update(app.bot, 2, text="more"))
        await asyncio.sleep(SETTLE_POLL_S * 3)  # health: allow HX013 -- the sweep must look and leave them
        assert _on_disk(adapter) == [1, 2] and not delivered
        await _flushed(adapter)
        assert len(delivered) == 1 and len(delivered[0]._update_files) == 2
        await async_wait_until(lambda: _on_disk(adapter) == [], what="the idle chat's deletion")


@pytest.mark.asyncio
async def test_a_question_that_joins_its_photo_brings_its_file(monkeypatch, tmp_path):
    download = AsyncMock(return_value=SimpleNamespace(
        file_path="offline.png", download_as_bytearray=AsyncMock(return_value=bytearray(b"offline"))))
    monkeypatch.setattr(PhotoSize, "get_file", download)
    monkeypatch.setattr("plugins.platforms.telegram.adapter.cache_image_from_bytes_async",
                        AsyncMock(return_value=str(tmp_path / "photo.png")))
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, delivered):
        await _open(adapter)
        adapter._media_batch_delay_seconds = 0.01
        photo = _raw(2, kind="photo")
        photo["message"]["message_id"] = 473
        await _fetch(adapter, _raw(1), photo)
        await app.process_update(update(app.bot, 1))
        await app.process_update(Update.de_json(photo, app.bot))
        works = kept(adapter.gateway_runner).updates.copy()
        await _flushed(adapter)
        assert len(delivered) == 1 and len(delivered[0]._update_files) == 2
        assert [works[p].message_id for p in delivered[0]._update_files] == ["472", "473"]  # each its own


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["command", "callback"])
async def test_what_acts_loses_its_file_first(monkeypatch, kind):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, _delivered):
        await _open(adapter)
        seen = []
        name = "_handle_command" if kind == "command" else "_handle_callback_query"
        for handler in app.handlers[0]:
            if getattr(handler.callback, "__name__", "") == name:
                async def _act(update, context):
                    seen.append(_on_disk(adapter))
                handler.callback = _act
        await _fetch(adapter, _raw(1, kind=kind))
        assert _on_disk(adapter) == [1]
        await app.process_update(update(app.bot, 1, kind=kind))
        assert seen == [[]]


@pytest.mark.asyncio
async def test_a_one_time_code_never_touches_the_disk(monkeypatch):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, _delivered):
        await _open(adapter)
        reply = _raw(3)
        reply["message"]["reply_to_message"] = {"message_id": 5}
        adapter._retired_vault_code_cards()[("42", "5")] = "88"  # a card that ended
        await _fetch(adapter, reply)
        assert _on_disk(adapter) == []
        adapter._vault_code_replies()[("42", "6")] = SimpleNamespace()  # an open one
        await _fetch(adapter, _raw(1), _raw(2, chat=43))
        assert _on_disk(adapter) == [2]  # the other chat has none


@pytest.mark.asyncio
async def test_the_next_process_dispatches_what_was_left_although_it_has_a_receipt(monkeypatch):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, delivered):
        await _open(adapter)
        command = _raw(2, kind="command")
        command["message"]["date"] = 1700000000  # as after any start, one sent before it does not run
        await _fetch(adapter, _raw(1), command, _raw(3, chat=43, text="answered"))
        await app.process_update(update(app.bot, 1))
        await _flushed(adapter)
        await adapter._update_receipt_flush
        kept(adapter.gateway_runner).sweeping.cancel()  # the process is killed here
        assert len(delivered) == 1 and _on_disk(adapter) == [1, 2, 3]
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, delivered):
        adapter._observe_intake_update = AsyncMock(wraps=adapter._observe_intake_update)
        monkeypatch.setattr("gateway.drain_notice._taken_up", lambda runner, route, own, mid: ":43" in route)
        await _open(adapter)
        assert [(e.text, e._maybe_answered) for e in delivered] == [("hello", True)]  # before the first poll
        assert adapter._updates_dispatched_total == 0 and adapter._intake_last_update_id is None
        await _fetch(adapter, _raw(1))  # Telegram never heard that it was delivered
        await app.process_update(update(app.bot, 1))
        await app.process_update(update(app.bot, 3, chat=43, text="answered"))
        await _flushed(adapter)
        assert len(delivered) == 1
        await async_wait_until(lambda: _on_disk(adapter) == [], what="all done")


@pytest.mark.asyncio
async def test_a_preparation_that_fails_leaves_the_file(monkeypatch):
    async with connected(monkeypatch, extra=SWITCH) as (adapter, app, delivered):
        files = await _open(adapter)
        monkeypatch.setattr(adapter, "_build_triggered_event", AsyncMock(side_effect=OSError("no network")))
        await _fetch(adapter, _raw(1))
        await app.process_update(update(app.bot, 1))
        assert not delivered and list(files.state.parked) and _on_disk(adapter) == [1]


async def _killed_with(monkeypatch, *raw):
    """A process fetched these and died before it dispatched one."""
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, _delivered):
        await _open(adapter)
        await _fetch(adapter, *raw)
        kept(adapter.gateway_runner).sweeping.cancel()


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_leftover_whose_answer_is_still_looked_for(monkeypatch):
    await _killed_with(monkeypatch, _raw(1))

    def _long_transcript(*args):
        time.sleep(SETTLE_POLL_S * 4)  # health: allow HX013 -- in a thread, over several looks of the sweep
        return False

    monkeypatch.setattr("gateway.drain_notice._taken_up", _long_transcript)
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, delivered):
        await _open(adapter)
        assert [(len(e._update_files), e._maybe_answered) for e in delivered] == [(1, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["gateway.drain_notice._taken_up", "the event"])
async def test_a_leftover_that_cannot_be_looked_up_is_offered(monkeypatch, broken):
    await _killed_with(monkeypatch, _raw(1))

    def _fail(*args, **kw):
        raise RuntimeError("database is locked")

    if broken != "the event":
        monkeypatch.setattr(broken, _fail)
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, delivered):
        if broken == "the event":
            monkeypatch.setattr(adapter, "_leftover_event", _fail)
        await _open(adapter)
        assert [(e.text, len(e._update_files), e._maybe_answered) for e in delivered] == [("hello", 1, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_a_leftover_the_library_cannot_parse_does_not_stop_the_start(monkeypatch, caplog, late):
    broken = _raw(1)
    del broken["message"]["date"]
    await _killed_with(monkeypatch, broken, _raw(2))
    async with connected(monkeypatch, extra=SWITCH) as (adapter, _app, delivered):
        if late:
            monkeypatch.setattr("gateway.fork_ext.restart_followups.MAX_REPLAY_AGE_S", -1)
            monkeypatch.setattr("gateway.update_files.UpdateFiles.too_late", AsyncMock())
        files = await _open(adapter)
        assert [e.text for e in delivered] == ([] if late else ["hello"])
        assert [p.name.split("-")[2] for p in files.directory.glob("*.bad")] == ["1.bad"]
        assert caplog.text.count("could not be taken up") == 1
        if not late:
            assert await files.leftovers() == []  # a reconnect does not meet it again
