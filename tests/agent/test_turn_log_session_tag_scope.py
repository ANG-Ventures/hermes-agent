"""A turn's ``[session]`` log tag lives exactly as long as the turn holds its thread (t_ad30510c).

``hermes_logging._session_context`` is a threading.local set at turn start. The API server runs
turns on the loop's default executor, and the boomerang-wake child and the outbox acks run on the
same executor through ``asyncio.to_thread``. Before the fix the tag stayed on the thread after the
turn, so those background lines carried whichever session's turn last ran there: on 2026-12-09 the
wake fork of deleg_afcb2ef2 (owner 20261208_145814_e62b005a) and the outbox ack of deleg_6d30b361
(owner 60481a70452e) were both logged under api_server session 7a0860ba8657.

The tag is handed back where the THREAD is handed back, not where run_conversation ends: the
turn's closing lines (written after run_conversation returns, still on that thread) keep its tag.
Boundaries: the API worker job, the gateway executor job, and ``_inline_turn`` (a child turn run on
its parent's thread). A detached child process has its own threads and needs none.
"""
from __future__ import annotations

import asyncio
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
closing = logging.getLogger("tests.turn_closing")


@pytest.fixture
def real_loop_turn(monkeypatch):
    """conversation_loop.run_conversation with only the turn body faked (it sets the tag)."""
    def fake_turn(agent, user_message, **_kwargs):
        hermes_logging.set_session_context(agent.session_id)  # as build_turn_context does
        return {"completed": True, "messages": []}

    monkeypatch.setattr(conversation_loop, "_run_conversation_turn", fake_turn)
    monkeypatch.setattr("agent.turn_context.export_current_turn_boundary", lambda a, r, m: r)

    def turn(session_id):
        conversation_loop.run_conversation(SimpleNamespace(session_id=session_id), "hi")
        closing.info("turn closing line")  # e.g. gateway 'Session split detected', turn tail timing

    return turn


def _api_turn(pool, fn):
    """Run ``fn`` as an API-server turn on ``pool`` (the loop's default executor)."""
    from gateway.platforms.api_server_runs import _submit_api_worker

    loop = SimpleNamespace(run_in_executor=lambda executor, job: pool.submit(job))
    return _submit_api_worker(loop, fn).result()


@pytest.fixture
def one_thread(real_loop_turn):
    """A single worker, so the background call reuses the turn's thread like the pool did."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(hermes_logging.clear_session_context).result()
        _api_turn(pool, lambda: real_loop_turn(TURN_SID))
        yield pool


def _tags(caplog, logger_name):
    return [r.session_tag for r in caplog.records if r.name == logger_name]


def test_wake_fork_line_does_not_carry_the_previous_turns_tag(one_thread, monkeypatch, caplog):
    from gateway import kanban_boomerang_wake as wake
    from agent.subagents import spawn as delegate_tool

    def fake_delegate(**_kwargs):
        delegate_tool.logger.info("boomerang.route delegation=deleg_afcb2ef2 owner=20261208_145814_e62b005a")
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake_delegate)
    caplog.set_level(logging.INFO, logger="agent.subagents.spawn")
    parent = SimpleNamespace(session_id="20261208_145814_e62b005a")
    with contextlib.suppress(Exception):  # only the line logged before any result parsing matters
        one_thread.submit(wake._run_child_once, parent, "goal", "fork", None).result()
    assert _tags(caplog, "agent.subagents.spawn") == [""]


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


def test_api_turn_closing_lines_keep_the_turn_tag_and_the_thread_is_handed_back(real_loop_turn, caplog):
    caplog.set_level(logging.INFO, logger=closing.name)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(hermes_logging.clear_session_context).result()
        _api_turn(pool, lambda: real_loop_turn(TURN_SID))
        pool.submit(closing.info, "next unrelated job").result()
    assert _tags(caplog, closing.name) == [f" [{TURN_SID}]", ""]


def test_gateway_turn_closing_lines_keep_the_turn_tag_and_the_thread_is_handed_back(real_loop_turn, caplog):
    from gateway.run import GatewayRunner

    caplog.set_level(logging.INFO, logger=closing.name)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(hermes_logging.clear_session_context).result()
        for kind in ("turn", "housekeeping"):
            asyncio.run(GatewayRunner._submit_with_context(
                SimpleNamespace(), pool, kind, real_loop_turn, "20261201_232346_16a13b62"))
            pool.submit(closing.info, "next unrelated job").result()
    assert _tags(caplog, closing.name) == [" [20261201_232346_16a13b62]", ""] * 2


def test_inline_child_closing_lines_carry_the_child_tag_then_the_parent_tag(real_loop_turn, caplog):
    """Schema-retry / correction child turns run on the parent's thread under _inline_turn."""
    from agent.subagents.spawn import _inline_turn

    caplog.set_level(logging.INFO, logger=closing.name)
    hermes_logging.set_session_context("parent")
    try:
        with _inline_turn(SimpleNamespace()):
            real_loop_turn("child")
        closing.info("parent's later line")
    finally:
        hermes_logging.clear_session_context()
    assert _tags(caplog, closing.name) == [" [child]", " [parent]"]


def test_nested_turn_restores_the_outer_tag(real_loop_turn):
    """A turn run inline inside another turn hands the outer session's tag back, not none."""
    from agent.subagents.spawn import _inline_turn

    hermes_logging.set_session_context("outer")
    try:
        with _inline_turn(SimpleNamespace()):
            real_loop_turn("inner")
        assert hermes_logging._session_context.session_id == "outer"
    finally:
        hermes_logging.clear_session_context()
