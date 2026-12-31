"""The real iteration-cap exit notifies and wakes the owner, and the notice names the cap.

The event kind stays ``timed_out`` (no new stored value), so every consumer list is unchanged;
the notice reads the ``capped:`` error text and names the cap.
"""
from __future__ import annotations

import asyncio
import logging

from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn


class RecordingAdapter:
    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def test_capped_worker_notifies_and_wakes_the_origin(tmp_path, monkeypatch, kanban_worker):
    """The real iteration-cap exit produces the subscriber's notice and the wake turn."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "capped-wake.db"))
    kb.init_db()
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    with kbc.connect_closing() as conn:
        tid = kb.create_task(
            conn, boomerang_wake=False, title="runs out of turns", assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        conn.execute("UPDATE tasks SET max_retries = 99 WHERE id = ?", (tid,))
        conn.commit()
        kbn.add_notify_sub(
            conn, task_id=tid, platform="telegram", chat_id="chat-1",
            chat_type="dm", delivery_mode="notify+wake",
        )
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
    with kbc.connect_closing() as conn:
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "timed_out" in kinds and "capped" not in kinds

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1, adapter.sent
    assert "iteration cap (300 turns)" in adapter.sent[0]["text"]
    assert "the dispatcher retries it until the consecutive-failure limit is reached" in adapter.sent[0]["text"], adapter.sent[0]["text"]
    assert len(adapter.handled) == 1, "a capped worker must wake the origin session"
    wake = getattr(adapter.handled[0], "text", "") or ""
    assert tid in wake


def test_capped_run_that_trips_the_failure_limit_is_not_called_a_spawn_failure(tmp_path, monkeypatch, kanban_worker):
    """max_retries=1: the cap trips the breaker, the stored kind stays gave_up, the notice names the cap."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "capped-gave-up.db"))
    kb.init_db()
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    with kbc.connect_closing() as conn:
        tid = kb.create_task(
            conn, boomerang_wake=False, title="runs out of turns once", assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        conn.execute("UPDATE tasks SET max_retries = 1 WHERE id = ?", (tid,))
        conn.commit()
        kbn.add_notify_sub(
            conn, task_id=tid, platform="telegram", chat_id="chat-1",
            chat_type="dm", delivery_mode="notify",
        )
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
    with kbc.connect_closing() as conn:
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "gave_up" in kinds and "capped" not in kinds, kinds

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    texts = [s["text"] for s in adapter.sent]
    gave_up = [t for t in texts if "gave up" in t]
    assert len(gave_up) == 1, texts
    assert "spawn failures" not in gave_up[0], gave_up[0]
    assert "gave up after 1 failed runs" in gave_up[0], gave_up[0]
    assert "iteration cap (300 turns)" in gave_up[0], gave_up[0]
    assert "no further automatic retry" in gave_up[0], gave_up[0]
