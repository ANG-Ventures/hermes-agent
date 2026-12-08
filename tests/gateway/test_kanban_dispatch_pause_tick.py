"""The running gateway dispatcher reads the dispatch-pause marker every tick (t_86945556).

Real watcher loop + real board (harness from test_kanban_dispatcher_standby): with the marker present no tick runs
dispatch_once, so a ready card is not placed and a running card (claim already expired, which a normal tick would
reclaim) is not touched; removing the marker resumes on the very next tick, with no restart.
"""

import asyncio

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_dispatch_pause as kdp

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
