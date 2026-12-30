"""An interactive exit books the turn it cuts short under that turn's own id, and nothing when no turn runs.

Both interactive exits (the TUI/Desktop session close and the classic CLI's quit) fired ``on_session_end`` without a
turn id, and Blackbox stored a 0-token row under a new id, linked to no turn (t_067f1e1c).
"""
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.usage_pricing import CanonicalUsage
from plugins import blackbox
from plugins.blackbox import store

TURN = "sess:task:turn1"


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    """The ``on_session_end`` calls, each also delivered to the real Blackbox hook and store."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {"enabled": True, "alerts_enabled": False, "retention_days": 3650})
    monkeypatch.setattr(blackbox, "_provisional_turns", {})
    monkeypatch.setattr(blackbox, "_sessions", {"sess": {"ts_start": 50.0, "tools": [], "tool_calls": []}})
    fired = []

    def invoke_hook(name, **kwargs):
        if name != "on_session_end":
            return []
        fired.append(kwargs)
        return [blackbox._on_session_end(**kwargs)]

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoke_hook)
    return fired


def _agent():
    """An agent in a turn whose one accepted call ran on a fallback; the live route is its primary again."""
    route = {"provider": "claude-bpr", "model": "claude-opus-5-5", "model_slot": "rung", "reasoning_effort": "high"}
    blackbox.record_api_call(
        turn_id=TURN, seq=0, ts=100.0, provider="claude-bpr", model="claude-opus-5-5",
        usage=CanonicalUsage(input_tokens=10, output_tokens=5), api_mode="anthropic_messages", sub_key=None,
        attribution="wire", http_status=200, relay_synthetic=False, route_id=None)
    return SimpleNamespace(
        session_id="sess", platform="tui", provider="primary", model="primary-model", base_url="", api_mode="",
        reasoning_config={"enabled": True, "effort": "low"}, _current_turn_id=TURN, _current_task_id="task",
        _chat_id="", _chat_name="", _blackbox_turn_calls=(TURN, [{"route": route}]))


def _finish(agent):
    from agent.turn_finalizer import emit_session_end

    call = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
                          "total_tokens"), 1)
    emit_session_end(
        agent, turn_id=TURN, effective_task_id="task", completed=True, failed=False, interrupted=False,
        turn_exit_reason=None, original_user_message="hi", final_response="done",
        turn_calls=[{**call, **agent._blackbox_turn_calls[1][0]}])


def _close_tui(agent):
    from tui_gateway.server import _finalize_session

    _finalize_session({"agent": agent, "history": [], "history_lock": threading.Lock(), "session_key": "sess"})


def _quit_cli(agent):
    import cli as cli_mod

    cli = cli_mod.HermesCLI()
    cli.agent, cli._agent_running, cli._session_db = agent, True, MagicMock()
    with patch.object(cli_mod, "_run_cleanup"), patch.object(cli, "_print_exit_summary"), \
            patch.object(cli, "_release_active_session"):
        cli._tui_shutdown()


def _history():
    """What only the session buffer knows of the turn: its start, its tools and their previews."""
    with sqlite3.connect(store._db_path()) as conn:
        ((start, tools),) = conn.execute("SELECT ts_start, tools FROM turns").fetchall()
        return start, tools, [n for (n,) in conn.execute("SELECT name FROM turn_tool_calls")]


def _rows():
    with sqlite3.connect(store._db_path()) as conn:
        return conn.execute("SELECT turn_id, provider, model, model_slot, reasoning_effort, input_tokens, interrupted"
                            " FROM turns").fetchall()


@pytest.mark.parametrize("leave", [_close_tui, _quit_cli])
def test_an_exit_mid_turn_books_that_turn(hooks, leave):
    agent = _agent()
    blackbox._on_post_tool_call(tool_name="terminal", session_id="sess", args={"command": "ls"}, result="ok")
    history = (50.0, '["terminal"]', ["terminal"])
    leave(agent)
    assert _rows() == [(TURN, "claude-bpr", "claude-opus-5-5", "rung", "high", 10, 1)]
    assert _history() == history
    _finish(agent)  # the turn unwinds after all: its own row replaces the interrupted one, and loses nothing
    assert [(r[0], r[-1]) for r in _rows()] == [(TURN, 0)]
    assert _history() == history
    assert [h["turn_id"] for h in hooks] == [TURN, TURN]  # plugins heard both ends


def test_an_exit_hook_that_timed_out_does_not_cost_the_turn_its_own_row(hooks, monkeypatch):
    """Prism bb386320a7d6: another process holds turns.db, so the exit's callback outlives its budget. The dispatcher
    skipped the turn's own end as the same call still running, and the interrupted row stayed."""
    from hermes_cli.plugins import PluginManager

    manager, agent = PluginManager(), _agent()
    manager._hooks["on_session_end"] = [blackbox._on_session_end]
    monkeypatch.setattr("hermes_cli.plugins._resolve_hook_callback_timeout", lambda: 0.2)
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", manager.invoke_hook)
    before = set(threading.enumerate())
    with sqlite3.connect(store._db_path(), isolation_level=None) as other:
        other.execute("BEGIN IMMEDIATE")
        _close_tui(agent)
        _finish(agent)
        other.execute("ROLLBACK")
    for thread in set(threading.enumerate()) - before:
        if thread.name.startswith("hermes-hook-"):
            thread.join(30)
    assert [(r[0], r[-1]) for r in _rows()] == [(TURN, 0)]


def test_a_call_that_lands_after_the_exit_keeps_the_turns_history(hooks):
    """Prism 58c5c8081425: the chat is resumed and its next turn fills the session's buffer; then the closed turn's
    last call lands. Its row takes the call's usage, not the next turn's tools."""
    agent = _agent()
    blackbox._on_post_tool_call(tool_name="terminal", session_id="sess", args={"command": "ls"}, result="ok")
    _close_tui(agent)
    blackbox._sessions["sess"] = {"ts_start": 900.0, "tools": [], "tool_calls": []}
    blackbox._on_post_tool_call(tool_name="web_search", session_id="sess", args={}, result="ok")
    blackbox.record_api_call(
        turn_id=TURN, seq=1, ts=901.0, provider="claude-bpr", model="claude-opus-5-5",
        usage=CanonicalUsage(input_tokens=7, output_tokens=5), api_mode="anthropic_messages", sub_key=None,
        attribution="wire", http_status=200, relay_synthetic=False, route_id=None)
    assert [r[5] for r in _rows()] == [17]
    assert _history() == (50.0, '["terminal"]', ["terminal"])


@pytest.mark.parametrize("leave", [_close_tui, _quit_cli])
def test_typed_subscribers_still_tell_an_interactive_exit_from_the_turns_end(hooks, leave):
    """Prism 7978a6b33a3d: the exit now names its turn, and must stay an ``InterruptedCleanup`` for a subscriber
    that skips those, also after the event crossed to a plugin host."""
    from dataclasses import fields

    from hermes_sdk.hooks import InterruptedCleanup, TurnEnded, turn

    agent = _agent()
    leave(agent)
    _finish(agent)
    events = [turn.end.snapshot(h) for h in hooks]
    assert [(type(e), e.turn_id, e.provisional) for e in events] == [
        (InterruptedCleanup, TURN, True), (TurnEnded, TURN, None)]
    assert [type(turn.end.restore({f.name: getattr(e, f.name) for f in fields(e)})) for e in events] == [
        InterruptedCleanup, TurnEnded]


def test_a_signalled_one_shot_run_is_still_a_turn_end_for_typed_subscribers(hooks):
    """The process is going away: this is the only end that run reports."""
    import cli as cli_mod
    from hermes_sdk.hooks import TurnEnded, turn

    cli_mod._emit_interrupted_session_end(SimpleNamespace(agent=_agent()), reason="signal_15")
    (event,) = [turn.end.snapshot(h) for h in hooks]
    assert (type(event), event.turn_id, event.turn_exit_reason) == (TurnEnded, TURN, "signal_15")


def test_an_exit_after_a_signal_row_adds_to_it(hooks):
    """A signalled one-shot run is booked at the signal, then again at its exit: the tool that finished between the
    two is on the row, and the user's text the exit does not carry stays."""
    from agent.turn_finalizer import open_turn

    agent = _agent()
    blackbox._on_turn_abandoned(turn_id=TURN, session_id="sess", model="m", provider="p", user_message="hi",
                                terminal_error="signal_15")
    blackbox._on_post_tool_call(tool_name="terminal", session_id="sess")
    with open_turn(agent) as turn:
        assert blackbox._on_session_end(session_id="sess", completed=False, interrupted=True, terminal_error=None, **turn)
    assert _history()[1] == '["terminal"]'
    with sqlite3.connect(store._db_path()) as conn:
        assert conn.execute("SELECT user_text, terminal_error FROM turns").fetchall() == [("hi", "signal_15")]


def test_an_exit_that_waited_for_the_emit_lock_names_no_finished_turn():
    """Prism 719f284e0da9: while the exit waits, turn 1 ends and turn 2 runs and ends. The marker then names turn 2,
    so a turn id read before the wait would pass for an open turn 1 and overwrite its finished row."""
    from agent.turn_finalizer import _session_end_lock, open_turn

    agent, seen = _agent(), []
    lock = _session_end_lock(agent)
    waiting = threading.Event()

    class Lock:
        def acquire(self, timeout):
            waiting.set()
            return lock.acquire(timeout=timeout)

        release = lock.release

    agent._session_end_emit_lock = Lock()

    def leave():
        with open_turn(agent) as turn:
            seen.append(turn)

    with lock:
        thread = threading.Thread(target=leave)
        thread.start()
        assert waiting.wait(5)
        agent._current_turn_id = agent._session_end_emitted_turn_id = "sess:task:turn2"
    thread.join(5)
    assert seen == [None]


@pytest.mark.parametrize("leave", [_close_tui, _quit_cli])
def test_an_exit_after_the_turn_ended_leaves_its_row_alone(hooks, leave):
    """``_agent_running`` outlasts the turn's own hook, and a TUI session is mostly closed between turns."""
    agent = _agent()
    _finish(agent)
    before = _rows()
    leave(agent)
    assert _rows() == before and len(before) == 1
    assert [h.get("turn_id") for h in hooks] == [TURN, None]  # plugins still hear the exit; it names no turn


def test_closing_a_session_that_ran_no_turn_books_nothing(hooks):
    agent = _agent()
    agent._current_turn_id = ""
    store._connect().close()
    _close_tui(agent)
    assert len(hooks) == 1 and _rows() == []
