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


def _rows():
    with sqlite3.connect(store._db_path()) as conn:
        return conn.execute("SELECT turn_id, provider, model, model_slot, reasoning_effort, input_tokens, interrupted"
                            " FROM turns").fetchall()


@pytest.mark.parametrize("leave", [_close_tui, _quit_cli])
def test_an_exit_mid_turn_books_that_turn(hooks, leave):
    agent = _agent()
    leave(agent)
    assert _rows() == [(TURN, "claude-bpr", "claude-opus-5-5", "rung", "high", 10, 1)]
    _finish(agent)  # the turn unwinds after all: its own row replaces the interrupted one
    assert [(r[0], r[-1]) for r in _rows()] == [(TURN, 0)]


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
