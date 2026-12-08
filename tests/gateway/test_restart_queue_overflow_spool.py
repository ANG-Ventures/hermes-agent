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
