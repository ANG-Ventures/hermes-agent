"""A turn's ``[session]`` log tag must not outlive the turn on a pooled thread (t_ad30510c).

``hermes_logging._session_context`` is a threading.local set at turn start. The API server runs
turns on the loop's default executor, and the boomerang-wake child and the outbox acks run on the
same executor through ``asyncio.to_thread``. Before the fix the tag stayed on the thread after the
turn, so those background lines carried whichever session's turn last ran there: on 2026-12-09 the
wake fork of deleg_afcb2ef2 (owner 20261208_145814_e62b005a) and the outbox ack of deleg_6d30b361
(owner 60481a70452e) were both logged under api_server session 7a0860ba8657.
"""
from __future__ import annotations

import contextlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import hermes_logging
from agent import conversation_loop
from tools import async_delegation_store as store

TURN_SID = "7a0860ba8657"


@pytest.fixture
def one_thread(monkeypatch):
    """A single worker, so the background call reuses the turn's thread like the pool did."""
    def fake_turn(agent, user_message, **_kwargs):
        hermes_logging.set_session_context(agent.session_id)  # as build_turn_context does
        return {"completed": True, "messages": []}

    monkeypatch.setattr(conversation_loop, "_run_conversation_turn", fake_turn)
    monkeypatch.setattr("agent.turn_context.export_current_turn_boundary", lambda a, r, m: r)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(hermes_logging.clear_session_context).result()
        agent = SimpleNamespace(session_id=TURN_SID)
        pool.submit(conversation_loop.run_conversation, agent, "hi").result()
        yield pool


def _tags(caplog, logger_name):
    return [r.session_tag for r in caplog.records if r.name == logger_name]


def test_wake_fork_line_does_not_carry_the_previous_turns_tag(one_thread, monkeypatch, caplog):
    from gateway import kanban_boomerang_wake as wake
    from tools import delegate_tool

    def fake_delegate(**_kwargs):
        delegate_tool.logger.info("boomerang.route delegation=deleg_afcb2ef2 owner=20261208_145814_e62b005a")
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake_delegate)
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    parent = SimpleNamespace(session_id="20261208_145814_e62b005a")
    with contextlib.suppress(Exception):  # only the line logged before any result parsing matters
        one_thread.submit(wake._run_child_once, parent, "goal", "fork", None).result()
    assert _tags(caplog, "tools.delegate_tool") == [""]


def test_outbox_ack_line_does_not_carry_the_previous_turns_tag(one_thread, monkeypatch, caplog):
    event_id = "deleg_6d30b361:terminal:g0"
    registry = {"records": {"deleg_6d30b361": {"state": "running",
                                               "outbox": [{"event_id": event_id, "state": "admitted"}]}}}

    @contextlib.contextmanager
    def fake_locked(path=None, **_kwargs):
        yield registry

    monkeypatch.setattr(store, "locked_registry", fake_locked)
    caplog.set_level(logging.INFO, logger="tools.async_delegation_store")
    assert one_thread.submit(store.acknowledge, event_id, outcome="delivered").result()
    assert _tags(caplog, "tools.async_delegation_store") == [""]


def test_nested_turn_restores_the_outer_tag(monkeypatch):
    """A turn run inline inside another turn hands the outer session's tag back, not none."""
    def fake_turn(agent, user_message, **_kwargs):
        hermes_logging.set_session_context(agent.session_id)
        return {"completed": True, "messages": []}

    monkeypatch.setattr(conversation_loop, "_run_conversation_turn", fake_turn)
    monkeypatch.setattr("agent.turn_context.export_current_turn_boundary", lambda a, r, m: r)
    hermes_logging.set_session_context("outer")
    try:
        conversation_loop.run_conversation(SimpleNamespace(session_id="inner"), "hi")
        assert hermes_logging._session_context.session_id == "outer"
    finally:
        hermes_logging.clear_session_context()
