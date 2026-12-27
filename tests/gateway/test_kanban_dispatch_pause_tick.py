"""The running gateway dispatcher reads the dispatch-pause marker every tick (t_86945556).

Real watcher loop + real board (harness from test_kanban_dispatcher_standby): with the marker present no tick runs
dispatch_once, so a ready card is not placed and a running card (claim already expired, which a normal tick would
reclaim) is not touched; removing the marker resumes on the very next tick, with no restart.
"""

import asyncio

import pytest

from agent import estop
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatch_pause as kdp
from hermes_cli import kanban_dispatch_turn as turn

from tests.gateway.test_kanban_dispatcher_standby import cancel, harness, runner  # noqa: F401  (fixture)


def _row(tid):
    with kb.connect_closing() as conn:
        r = conn.execute("SELECT status, claim_lock, claim_expires, current_run_id FROM tasks WHERE id=?",
                         (tid,)).fetchone()
    return tuple(r)


@pytest.mark.asyncio
async def test_marker_holds_every_tick_and_resume_needs_no_restart(harness, monkeypatch):
    h = harness
    monkeypatch.setattr(kdp, "_logged_key", None)
    with kb.connect_closing() as conn:
        ready = kb.create_task(conn, title="ready card", assignee="worker")
        running = kb.create_task(conn, title="running card", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='running', claim_lock='elsewhere:1', claim_expires=1 WHERE id=?",
                         (running,))
    before = {ready: _row(ready), running: _row(running)}
    assert before[ready][0] == "ready"
    kdp.engage("containment test", "pytest")

    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    try:
        _, resume = await h.clock.paused(task)
        for _ in range(6):   # the loop sleeps in 1 s slices: three paused 2 s ticks
            resume.set_result(None)
            _, resume = await h.clock.paused(task)
        h.dispatch.assert_not_called()
        assert {ready: _row(ready), running: _row(running)} == before
        assert h.reaper.called, "zombie reaping still runs while dispatch is paused"

        h.dispatch.side_effect = lambda *a, **k: None   # never spawn a real worker from the test
        kdp.disengage()
        slept = 0.0
        while h.dispatch.call_count == 0 and slept < 10:
            resume.set_result(None)
            delay, resume = await h.clock.paused(task)
            slept += delay
        interval = h.cfg["kanban"]["dispatch_interval_seconds"]
        assert h.dispatch.call_count == 1 and slept <= interval, (
            f"removing the marker must resume within one tick ({interval} s); dispatched after {slept} s")
    finally:
        await cancel(task, b)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [lambda: kdp.engage("containment", "pytest"), lambda: estop.engage("containment")],
                         ids=["dispatch-pause", "estop"])
async def test_a_pause_set_while_the_tick_waits_for_the_board_lock_starts_no_worker(request, monkeypatch, pause):
    """t_3e5a3881: the gate was read before the tick queued for the lock; the pause came during that wait. The tick
    that then gets the lock changes nothing: no spawn, and an expired claim is not reclaimed either."""
    h = request.getfixturevalue("harness")
    monkeypatch.setattr(kdp, "_logged_key", None)
    started, swept = [], []
    monkeypatch.setattr(kbd, "_release_finished_resources", lambda *a: swept.append(a))
    monkeypatch.setattr(kbd, "_default_spawn", lambda task, *a, **k: started.append(task.id))
    with kb.connect_closing() as conn:
        ready = kb.create_task(conn, title="ready card", assignee="default")
        running = kb.create_task(conn, title="running card", assignee="default")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='running', claim_lock='elsewhere:1', claim_expires=1 WHERE id=?",
                         (running,))
    before = {ready: _row(ready), running: _row(running)}
    db_path = kb.kanban_db_path(board="default")

    b = runner()
    task = asyncio.create_task(b._kanban_dispatcher_watcher())
    try:
        with kbc._dispatch_tick_lock(db_path, who="admit t_hold") as held:
            assert held
            _, resume = await h.clock.paused(task)
            resume.set_result(None)
            assert await asyncio.to_thread(kbc.poll_until, lambda: turn.tick_is_waiting(db_path), 60, 0.01)
            pause()
        _, resume = await h.clock.paused(task)
        assert h.dispatch.call_count == 1
        assert not started and not swept
        assert {ready: _row(ready), running: _row(running)} == before

        kdp.disengage()
        estop.disengage()
        for _ in range(4):
            resume.set_result(None)
            _, resume = await h.clock.paused(task)
            if _row(running) != before[running]:
                break
        # Not the spawns: those also depend on this host's real load and memory.
        assert _row(running) != before[running], "the next tick reclaims the expired claim: only the pause held it"
    finally:
        await cancel(task, b)
