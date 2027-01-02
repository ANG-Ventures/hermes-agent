"""A busy session's queued items (slot + overflow wakes + held) survive a graceful restart.

2026-12-07 22:31 (t_1e76a94a): a session with 1 slot item + ~31 queued kanban wakes went through a
deploy restart; the shutdown watchdog force-exited while ``stop()`` was still in
``_stop_finalize_agents_and_adapters``. The only overflow spool was the LATE sweep in
``_stop_release_runtime_state``, which never ran, so every overflow wake died with the process.
Only the item the interrupted turn's own drain dequeued was spooled (1 of 32).

The rig drives the real ``stop(restart=True)`` and a fresh runner's real ``start()``. The watchdog
force-exit is modelled as the process dying right after the drain/interrupt phases: every later
stop phase raises ``_ProcessDied`` (a BaseException, like ``os._exit``, no cleanup runs).
Oracle: the boot adapter's ``handle_message`` receipts and the boot runner's held store.
"""

import asyncio
import logging

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.run import GatewayRunner
from gateway.session import SessionSource

KEY = "agent:main:telegram:dm:701"
N_WAKES = 31
M_HELD = 2


class _ProcessDied(BaseException):
    """Stands in for the watchdog's os._exit: nothing after it runs."""


class _RecordingAdapter(BasePlatformAdapter):
    def __init__(self, platform, events):
        super().__init__(PlatformConfig(enabled=True, token="t"), platform)
        self._events = events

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
        self._events.append(event)


def _runner(tmp_path, events):
    runner = GatewayRunner(
        GatewayConfig(
            platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")},
            sessions_dir=tmp_path / "sessions",
        )
    )
    runner._create_adapter = lambda platform, cfg: _RecordingAdapter(platform, events)

    async def _no_secondary():
        return 0

    runner._start_secondary_profile_adapters = _no_secondary
    return runner


def _src():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="701", chat_type="dm", user_id="u701")


def _wake(i):
    return MessageEvent(text=f"wake {i}", message_type=MessageType.TEXT, source=_src(), internal=True)


def _person(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_src())


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


def _park(runner, *, person_in_overflow=False):
    adapter = runner.adapters[Platform.TELEGRAM]
    runner._enqueue_fifo(KEY, _wake(0), adapter)            # the slot
    for i in range(1, N_WAKES + 1):                          # the overflow tail
        runner._enqueue_fifo(KEY, _wake(i), adapter)
        if person_in_overflow and i == 5:
            runner._enqueue_fifo(KEY, _person("person after wake 5"), adapter)
    runner._held_queues = {KEY: [_person(f"held {j}") for j in range(M_HELD)]}
    expect = N_WAKES + 1 + (1 if person_in_overflow else 0)
    assert runner._queue_depth(KEY, adapter=adapter) == expect


async def _restart_and_boot(home, monkeypatch, *, watchdog_kill, person_in_overflow=False):
    first = _runner(home, [])
    await asyncio.wait_for(first.start(), timeout=60)
    _park(first, person_in_overflow=person_in_overflow)
    if watchdog_kill:
        async def _died(self, ctx):
            raise _ProcessDied()

        with monkeypatch.context() as mp, pytest.raises(_ProcessDied):
            mp.setattr(GatewayRunner, "_stop_finalize_agents_and_adapters", _died)
            await asyncio.wait_for(first.stop(restart=True, service_restart=False), timeout=60)
    else:
        await asyncio.wait_for(first.stop(restart=True, service_restart=False), timeout=60)
    spooled = len(list(rf.spool_dir().glob("*.json")))

    events: list = []
    boot = _runner(home, events)
    try:
        await asyncio.wait_for(boot.start(), timeout=60)
        for _ in range(100):
            if events and not list(rf.spool_dir().glob("*.json")):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.2)
        held = [e.text for e in (boot._held_queues.get(KEY) or [])]
    finally:
        await asyncio.wait_for(boot.stop(), timeout=30)
    return spooled, events, held


@pytest.mark.asyncio
@pytest.mark.parametrize("watchdog_kill", [False, True], ids=["clean-stop", "watchdog-kill"])
async def test_slot_overflow_and_held_all_come_back(home, monkeypatch, caplog, watchdog_kill):
    with caplog.at_level(logging.INFO):
        spooled, events, held = await _restart_and_boot(home, monkeypatch, watchdog_kill=watchdog_kill)

    texts = [e.text for e in events]
    assert texts == [f"wake {i}" for i in range(N_WAKES + 1)], (spooled, len(texts), texts[:3])
    assert all(e.internal for e in events), "system wakes must replay as system items"
    assert held == [f"held {j}" for j in range(M_HELD)]
    assert spooled == N_WAKES + 1 + M_HELD
    assert "restart_followup_lost" not in caplog.text
    assert f"PHASE=restart_queue_spooled session={KEY} slot=1 overflow={N_WAKES}" in caplog.text
    assert f"PHASE=restart_followups_replayed queued={N_WAKES + 1} " in caplog.text


@pytest.mark.asyncio
async def test_person_item_replays_first(home, monkeypatch):
    """Person-first order holds across the restart: the queued person item is spooled ahead of the
    wakes queued before it, the same order the old life's drain would have run them."""
    _, events, _ = await _restart_and_boot(home, monkeypatch, watchdog_kill=True, person_in_overflow=True)

    texts = [e.text for e in events]
    assert texts[0] == "person after wake 5", texts[:3]
    assert texts[1:] == [f"wake {i}" for i in range(N_WAKES + 1)]
    assert events[0].internal is False


def _nested(depth):
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.asyncio
async def test_one_unserializable_item_does_not_cost_the_rest(home, monkeypatch):
    """Prism ffdc1d02b918: a writer that RAISES (json.dumps RecursionError on deeply nested metadata)
    must not drop the items behind it; the bad item goes back on the overflow for the flush."""
    first = _runner(home, [])
    await asyncio.wait_for(first.start(), timeout=60)
    try:
        adapter = first.adapters[Platform.TELEGRAM]
        poison = _wake("poison")
        poison.metadata = {"nested": _nested(2000)}
        first._enqueue_fifo(KEY, poison, adapter)
        for i in range(1, 4):
            first._enqueue_fifo(KEY, _wake(i), adapter)
        n = await first._spool_queued_for_restart()
        assert n == 3
        assert list(first._queued_events.get(KEY) or []) == [poison]
        assert not adapter._pending_messages
        spooled = len(list(rf.spool_dir().glob("*.json")))
        assert spooled == 3, spooled
    finally:
        first._queued_events.pop(KEY, None)
        await asyncio.wait_for(first.stop(), timeout=30)


@pytest.mark.asyncio
async def test_secondary_profile_slot_is_taken_with_its_overflow(home, caplog):
    """Prism 1a3898e61fe9: a multiplex (secondary-profile) adapter's slot is spooled in the early
    sweep with the session's overflow, slot first, instead of being left for a teardown that a
    watchdog force-exit skips."""
    first = _runner(home, [])
    await asyncio.wait_for(first.start(), timeout=60)
    try:
        work = _RecordingAdapter(Platform.TELEGRAM, [])
        first._profile_adapters = {"work": {Platform.TELEGRAM: work}}
        key = "agent:work:telegram:dm:701"
        work._pending_messages[key] = _wake("A")
        first._session_state(key).conversation.queued_events.append(_wake("B"))
        with caplog.at_level(logging.INFO):
            n = await first._spool_queued_for_restart()
        assert n == 2
        assert not work._pending_messages
        assert not list(first._queued_events.get(key) or [])
        assert f"PHASE=restart_queue_spooled session={key} slot=1 overflow=1 spooled=2" in caplog.text
    finally:
        first._profile_adapters = {}
        await asyncio.wait_for(first.stop(), timeout=30)


@pytest.mark.asyncio
async def test_cancel_mid_spool_puts_every_unwritten_session_back(home, monkeypatch):
    """Prism 1a3898e61fe9 (round 2): cancelling the sweep while the FIRST session's write is
    suspended must leave the second session's items (never visited) back on its overflow too."""
    first = _runner(home, [])
    await asyncio.wait_for(first.start(), timeout=60)
    key2 = KEY + "x"
    try:
        q1 = first._session_state(KEY).conversation.queued_events
        q2 = first._session_state(key2).conversation.queued_events
        a, b, c = _wake("a"), _wake("b"), _wake("c")
        q1.append(a)
        q2.extend([b, c])
        entered = asyncio.Event()

        async def _hang(key, event, _ctx):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(first, "_preserve_followup_across_restart", _hang)
        task = asyncio.ensure_future(first._spool_queued_for_restart())
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(first._queued_events.get(KEY) or []) == [a]
        assert list(first._queued_events.get(key2) or []) == [b, c]
    finally:
        monkeypatch.undo()
        first._queued_events.pop(KEY, None)
        first._queued_events.pop(key2, None)
        await asyncio.wait_for(first.stop(), timeout=30)


@pytest.mark.asyncio
async def test_shared_event_written_for_one_session_is_restored_to_the_other(home, monkeypatch):
    """Prism 1a3898e61fe9 / 86cc04791158 (round 3): one event object queued under two sessions,
    spooled for the first and failed for the second, must go back on the second's overflow."""
    first = _runner(home, [])
    await asyncio.wait_for(first.start(), timeout=60)
    key2 = KEY + "x"
    try:
        shared = _wake("shared")
        first._session_state(KEY).conversation.queued_events.append(shared)
        first._session_state(key2).conversation.queued_events.append(shared)

        async def _only_first(key, event, _ctx):
            return key == KEY

        monkeypatch.setattr(first, "_preserve_followup_across_restart", _only_first)
        assert await first._spool_queued_for_restart() == 1
        assert list(first._queued_events.get(KEY) or []) == []
        assert list(first._queued_events.get(key2) or []) == [shared]
    finally:
        monkeypatch.undo()
        first._queued_events.pop(KEY, None)
        first._queued_events.pop(key2, None)
        await asyncio.wait_for(first.stop(), timeout=30)


@pytest.mark.asyncio
async def test_a_message_waiting_on_a_replaced_adapter_survives_a_gateway_stop(home):
    """An adapter replaced by a config edit keeps its running turn and what waits behind it; a gateway
    stop before that turn ends must spool the waiting message too (t_f92448df)."""
    runner = _runner(home, [])
    old = _RecordingAdapter(Platform.TELEGRAM, [])
    turn = asyncio.create_task(asyncio.Event().wait())
    old._background_tasks.add(turn)
    old._pending_messages[KEY] = _person("waits behind the turn")
    await runner._disconnect_replaced_adapter(old, Platform.TELEGRAM)
    assert not turn.cancelling() and KEY in old._pending_messages
    runner.adapters[Platform.TELEGRAM] = _RecordingAdapter(Platform.TELEGRAM, [])
    assert await runner._spool_queued_for_restart() == 1
    turn.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("watchdog_kill", [False, True], ids=["clean-stop", "watchdog-kill"])
async def test_a_quick_command_kept_mid_turn_is_given_again_after_what_was_queued(
        home, monkeypatch, caplog, watchdog_kill):
    """It was only in memory and a stop dropped it: Discord reads it again, Telegram and Matrix do not (t_41c4d142).
    A kept /model is still dropped: its notice says so."""
    caplog.set_level(logging.INFO)
    park = _park

    def park_and_keep(runner, **kw):
        runner.config.quick_commands = {"council": {"type": "alias", "target": "/some-skill"}}
        runner._session_state(KEY).turn.agent = object()
        runner._defer_setting(KEY, "model", _person("/model fable"))
        assert runner._waits_for_idle(_person("/council why"))
        runner._defer_quick_command(KEY, _person("/council why"))
        runner._session_state(KEY).turn.agent = None
        park(runner, **kw)

    monkeypatch.setitem(globals(), "_park", park_and_keep)
    stored_when_given = []

    async def handle_message(self, event):
        if event.get_command():
            stored_when_given.append([p for p in rf.spool_dir().glob("*.json") if "/council" in p.read_text()])
        self._events.append(event)

    monkeypatch.setattr(_RecordingAdapter, "handle_message", handle_message)
    _spooled, events, _held = await _restart_and_boot(
        home, monkeypatch, watchdog_kill=watchdog_kill, person_in_overflow=True)
    texts = [e.text for e in events]
    assert texts.count("/council why") == 1 and texts[-1] == "/council why", texts
    assert events[-1].source.user_id == "u701" and not any("/model" in text for text in texts)
    assert stored_when_given == [[]]   # its file goes first: a kill right after it began must not run it again
