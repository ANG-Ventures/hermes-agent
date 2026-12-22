"""Fork canary K14: on a loaded host a card's wake arrives as a plain line, and ``notify-status`` says so.

One real notifier tick with no gate handed in: ``_wake_downgrade_reason`` must build it from config
(``kanban_wake_gate.gate_from_config``). ``kanban notify-status`` then reads the state that gate published
(``kanban_wake_gate.read_state``).

The two ``kanban_boomerang_default`` consumers (``_cmd_create``, ``decompose_triage_task``) have executing tests in
``test_kanban_boomerang_create_default.py``.

RED: drop the ``gate_from_config`` import in ``_wake_downgrade_reason``, or the ``read_state`` call in
``_cmd_notify_status``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_cli.kanban_wake_gate import WakeGate


class _Chat:
    def __init__(self):
        self.lines, self.turns = [], []

    async def send(self, chat_id, text, metadata=None):
        self.lines.append(text)

    async def handle_message(self, event):
        event._gateway_accepted = True
        self.turns.append(event)


@pytest.fixture
def blocked_card(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith(("HERMES_KANBAN", "HERMES_SESSION"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "config.yaml").write_text(
        "kanban:\n  wake_load_gate:\n    host_axis: load1\n    pause_above: 64\n    resume_below: 48\n"
        "    lane_headroom: false\n", encoding="utf-8")
    kb.init_db()
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="gated card", assignee="worker", boomerang_wake=False,
                              session_id="agent:main:telegram:dm:chat-1")
        kbn.add_notify_sub(conn, task_id=card, platform="telegram", chat_id="chat-1", chat_type="dm",
                           delivery_mode="notify+wake")
        kb.block_task(conn, card, reason="need a decision", kind="needs_input")
    return card


def _notifier_tick(monkeypatch, load: float) -> _Chat:
    monkeypatch.setitem(WakeGate.__init__.__kwdefaults__, "loadavg", lambda: (load, load, load))
    chat = _Chat()
    gateway = GatewayRunner.__new__(GatewayRunner)
    gateway._running = True
    gateway.adapters = {Platform.TELEGRAM: chat}
    gateway._kanban_sub_fail_counts = {}
    gateway._kanban_dispatcher_lock_handle = object()
    real_sleep = asyncio.sleep

    async def one_pass(delay):
        if delay != 5:
            gateway._running = False
        await real_sleep(0)

    with monkeypatch.context() as clock:
        clock.setattr(asyncio, "sleep", one_pass)
        asyncio.run(gateway._kanban_notifier_watcher(interval=1))
    return chat


def test_wake_on_a_loaded_host_is_a_line_and_the_gate_reports_notify(blocked_card, monkeypatch):
    assert "no state at" in kc.run_slash("notify-status")
    chat = _notifier_tick(monkeypatch, load=71.0)
    assert len(chat.lines) == 1 and "(notify: host load 71)" in chat.lines[0], chat.lines
    assert chat.turns == [], "a wake started an agent turn on a loaded host"
    status = kc.run_slash("notify-status")
    assert "wake gate: mode=notify  load1=71.0" in status and "pause_above=64.0" in status, status


def test_wake_on_an_idle_host_starts_the_turn_and_the_gate_reports_wake(blocked_card, monkeypatch):
    chat = _notifier_tick(monkeypatch, load=3.0)
    assert len(chat.turns) == 1 and "(notify:" not in chat.lines[0]
    assert "wake gate: mode=wake  load1=3.0" in kc.run_slash("notify-status")
