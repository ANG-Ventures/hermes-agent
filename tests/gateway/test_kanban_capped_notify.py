"""A ``capped`` kanban event notifies and wakes the owner exactly as ``timed_out`` did.

The iteration-cap exit used to book ``timed_out``; it now books ``capped``. Every gateway
consumer that listed ``timed_out`` must list ``capped`` too, or a budget-exhausted worker
stops notifying its subscriber and stops waking its owner.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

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


def test_capped_worker_notifies_and_wakes_the_origin(tmp_path, monkeypatch):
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
        assert kb.claim_task(conn, tid) is not None
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
    with kbc.connect_closing() as conn:
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "capped" in kinds and "timed_out" not in kinds

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1, adapter.sent
    assert "iteration cap (300 turns)" in adapter.sent[0]["text"]
    assert len(adapter.handled) == 1, "a capped worker must wake the origin session"
    wake = getattr(adapter.handled[0], "text", "") or ""
    assert tid in wake
    assert "hit its iteration cap" in wake


def test_notifier_module_lists_and_formats_capped():
    from gateway import kanban_watchers_notifier as wn

    assert "capped" in wn.TERMINAL_KINDS
    assert "capped" in wn._WAKE_KINDS
    ev = SimpleNamespace(kind="capped", payload={
        "error": "Iteration budget exhausted (300/300) — run capped before the task completed"})
    assert wn.diagnostic_event(ev)
    msg, _, _ = wn._EVENT_FORMATTERS["capped"](ev, SimpleNamespace(head="HEAD"))
    assert msg.startswith("⏱ HEAD") and "300-turn iteration cap" in msg
    bare = SimpleNamespace(kind="capped", payload={})
    msg, _, _ = wn._EVENT_FORMATTERS["capped"](bare, SimpleNamespace(head="HEAD"))
    assert "iteration cap" in msg


def test_owner_wake_and_lifecycle_kinds_treat_capped_as_timed_out():
    from gateway import kanban_lifecycle_inbox, kanban_notify_suppress, kanban_owner_wake, kanban_wake_disposition
    from gateway import kanban_watchers

    for kinds in (
        kanban_owner_wake.SCAN_KINDS, kanban_owner_wake.STUCK_KINDS, kanban_owner_wake.SUB_WAKE_KINDS,
        kanban_lifecycle_inbox.FAULT_KINDS, kanban_notify_suppress.NEVER_SUPPRESS,
        kanban_wake_disposition.CRASH_KINDS, kanban_watchers._NOTIFIER_WAKE_KINDS,
    ):
        assert ("timed_out" in kinds) == ("capped" in kinds), kinds


def test_tui_session_notification_formats_capped():
    from tui_gateway import session_notifications as sn

    assert "capped" in sn._KANBAN_NOTIFY_KINDS
    ev = SimpleNamespace(kind="capped", payload={
        "error": "Iteration budget exhausted (200/200) — run capped before the task completed"})
    text = sn._format_kanban_event_text({"task_id": "t_x"}, None, ev, "")
    assert text is not None and "iteration cap (200 turns)" in text
