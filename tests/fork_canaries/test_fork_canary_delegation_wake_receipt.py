"""Fork canary G25: a finished delegation's wake that got lost behind a busy turn is offered again.

Adapter admission only queues a completion wake. ``gateway/admitted_completion_sweep.py`` (fork-only) marks it
delivered once the parent transcript holds it, and re-queues it otherwise. The shipped tests call the sweep
directly, so they stay green when ``GatewayNotificationsMixin._async_delegation_watcher``
(gateway/run_notifications.py) stops running it: the parent then never hears about the finished work. These run
the real watcher loop.

The other half of the feature (a wake for a deleted home channel runs no turn) already goes red in
tests/gateway/test_discord_dead_home_wake.py.

RED-proven 2026-12-22 (card t_a0af515e): the ``sweep_admitted_completions(self)`` call removed from the watcher.
"""

import asyncio

import pytest

from gateway import admitted_completion_sweep as sweep
from tests.gateway.test_admitted_completion_sweep import _admitted, _persist_user_row
from tests.gateway.test_completion_delivery import (  # noqa: F401 - isolated_registry is an autouse fixture
    _json_outbox_states,
    _stop_after_sleeps,
    isolated_registry,
)


def _watch(monkeypatch, runner, ticks):
    _stop_after_sleeps(monkeypatch, runner, count=ticks + 1)  # one start-up sleep, then one per tick
    asyncio.run(asyncio.wait_for(runner._async_delegation_watcher(interval=0), 8))


@pytest.fixture
def no_waiting(monkeypatch):
    monkeypatch.setattr(sweep, "SWEEP_INTERVAL_S", 0.0)
    monkeypatch.setattr(sweep, "MIN_AGE_S", 0.0)


def test_wake_lost_in_memory_reaches_the_chat_again(monkeypatch, tmp_path, isolated_registry, no_waiting):  # noqa: F811
    runner, adapter, event = _admitted(tmp_path, isolated_registry)
    assert adapter.handle_message.await_count == 1  # admitted, then lost: no transcript row
    _watch(monkeypatch, runner, ticks=2)  # first miss marks it suspect, second re-queues it
    assert adapter.handle_message.await_count == 2, "the lost delegation wake was never offered again"
    assert event["event_id"] in adapter.handle_message.await_args.args[0].text


def test_wake_in_the_transcript_is_settled_and_not_repeated(monkeypatch, tmp_path, isolated_registry, no_waiting):  # noqa: F811
    runner, adapter, event = _admitted(tmp_path, isolated_registry)
    _persist_user_row(tmp_path, "parent-sess", f"[ASYNC DELEGATION BATCH COMPLETE]\nEvent: {event['event_id']}")
    _watch(monkeypatch, runner, ticks=3)
    assert _json_outbox_states(tmp_path) == ["delivered"], "a consumed wake was never acknowledged"
    assert adapter.handle_message.await_count == 1, "a consumed wake was delivered twice"
