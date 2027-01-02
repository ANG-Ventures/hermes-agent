"""Goal check-ins and a restart drain (t_4854ad91).

On 2027-01-01 a draining gateway sent the same "status due" wake every 15 s. Each was stored for the next start,
which gave every one of them a model turn. Oracles: the spool on disk and what the next start hands the adapter.
"""
import asyncio
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent.runtime_scope import bind_profile_scope
from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import MessageEvent, MessageType
from gateway.wake import deliver_wake
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner, make_restart_source
from hermes_cli.goals import manager as goals

SID = "goal-sess"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    goals._DB_CACHE.clear()
    yield tmp_path
    goals._DB_CACHE.clear()


def _gateway(*, draining):
    runner, adapter = make_restart_runner(RestartTestAdapter())
    adapter.set_message_handler(runner._handle_message)
    adapter.gateway_runner = runner
    runner.chat_queue_in_process = True
    runner._busy_input_mode = "queue"
    runner._draining = runner._restart_requested = draining
    source = make_restart_source(chat_id="4242")
    entry = SimpleNamespace(session_key=runner._session_key_for_source(source), session_id=SID, origin=source,
                            suspended=False)
    runner.session_store.list_sessions = lambda: [entry]
    runner.session_store.peek_session_id.side_effect = lambda key: SID if key == entry.session_key else None
    runner._restored_source = lambda e: e.origin
    return runner, adapter, entry


def _goal_with_a_status_due():
    mgr = goals.GoalManager(SID)
    mgr.set("ship it")
    mgr.set_report_minutes(20)
    mgr.state.created_at = mgr.state.last_turn_at = mgr.state.last_report_at = time.time() - 25 * 60
    mgr._save()
    return mgr.state.last_report_at


async def _ticks(runner, adapter, count):
    for _ in range(count):
        await runner._goal_idle_wake_scan()
        while tasks := [t for t in adapter._background_tasks if not t.done()]:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("begins", ["before the tick", "after the claim"])
async def test_a_draining_gateway_stores_no_goal_checkin_and_leaves_it_due(home, begins):
    runner, adapter, _entry = _gateway(draining=begins == "before the tick")
    asked_at = await asyncio.to_thread(_goal_with_a_status_due)
    hop = runner._run_in_executor_with_context

    async def _drain_begins(fn, *args):
        result = await hop(fn, *args)
        if fn.__name__ == "_still_active":
            runner._draining = runner._restart_requested = True
        return result

    runner._run_in_executor_with_context = _drain_begins
    await _ticks(runner, adapter, 4)
    assert rf.take_followups()[0] == []
    assert (await asyncio.to_thread(goals.load_goal, SID)).last_report_at == asked_at  # the next start's tick asks


async def _store(runner, source, *events):
    for event in events:
        event.source = source
        assert await runner._preserve_followup_across_restart(runner._session_key_for_source(source), event, None)


def _wake(runner, text, sub, *, age=0.0):
    event = runner._synthetic_prompt_event(make_restart_source(), text, internal=True, wake_kind="goal", wake_sub=sub)
    event._received_at = time.time() - age
    return event


async def _next_start(profile_home=None):
    """What the next process hands its adapter, in order."""
    runner, adapter, _entry = _gateway(draining=False)
    runner._profile_scope_key_for_source = lambda _source: profile_home
    got = []

    async def _take(event):
        got.append((event.source.chat_id, event.text))

    adapter.handle_message = _take
    await runner._load_restart_followups()
    await runner._drain_startup_restore_queue()
    assert rf.take_followups()[0] == []  # nothing is left for a third start
    return got


@pytest.mark.asyncio
async def test_the_next_start_replays_one_checkin_per_chat_and_everything_else_in_order(home):
    runner, _adapter, entry = _gateway(draining=True)
    typed = MessageEvent(text="typed", message_type=MessageType.TEXT, source=entry.origin)
    job = MessageEvent(text="job done", message_type=MessageType.TEXT, source=entry.origin, internal=True,
                       wake_kind="process")
    joined = _wake(runner, "check-in and a person's words", "check-in 1/3")
    joined._absorbed_person_input = True
    await _store(runner, entry.origin, _wake(runner, "status 1", "status due"), typed,
                 _wake(runner, "check-in", "check-in 1/3"), joined, job, _wake(runner, "go on", "continue"),
                 _wake(runner, "park", "park expired"), _wake(runner, "status 2", "status due"))
    await _store(runner, make_restart_source(chat_id="7"), _wake(runner, "other chat", "status due"))
    assert await _next_start() == [
        ("4242", "typed"), ("4242", "check-in and a person's words"), ("4242", "job done"), ("4242", "go on"),
        ("4242", "status 2"), ("7", "other chat")]


@pytest.mark.asyncio
async def test_job_results_labelled_as_goal_checkins_and_an_unreadable_event_all_replay(home):
    """A control-socket caller picks its wake's labels; it was told "delivered", so each result must run."""
    runner, adapter, entry = _gateway(draining=True)
    rf.spool_followup(entry.session_key, "old shape", entry.origin.to_dict(), event=["legacy"])
    for text in ("job 1 result", "job 2 result"):
        await deliver_wake(adapter, text=text, source=entry.origin, wake_kind="goal",
                           metadata={"wake_sub": "check-in"})
        await _ticks(runner, adapter, 1)
    assert [text for _chat, text in await _next_start()] == ["old shape", "job 1 result", "job 2 result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_age, replayed", [(60, ["check-in"]), (600, ["status 2"])])
@pytest.mark.parametrize("profile", [None, "served"])
async def test_a_status_due_is_dropped_once_a_status_went_out_after_it_was_made(home, profile, status_age, replayed):
    """Made 5 min ago, stored now: a status sent between the two answers it. A served profile has its own goals."""
    profile_home = home / "profiles" / profile if profile else None
    if profile_home:
        profile_home.mkdir(parents=True)

    def _status_sent():
        with bind_profile_scope(profile_home, hydrate_secrets=False) if profile_home else nullcontext():
            mgr = goals.GoalManager(SID)
            mgr.set("ship it")
            mgr.state.last_status_at = time.time() - status_age
            mgr._save()

    await asyncio.to_thread(_status_sent)
    runner, _adapter, entry = _gateway(draining=True)
    await _store(runner, entry.origin, _wake(runner, "status 1", "status due", age=320),
                 _wake(runner, "check-in", "check-in 1/3", age=310), _wake(runner, "status 2", "status due", age=300))
    assert [text for _chat, text in await _next_start(profile_home)] == replayed
