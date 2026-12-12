"""The poll-only promotion note points the model at process(action="wait"), not a poll loop.

A session that cannot receive completion notifications gets a promoted background process; the
note must name the blocking wait action (process_registry exposes it) instead of telling the model
to burn a request per poll.
"""
import json

from tools.terminal_tool import _with_promoted_note


def _note(notify: bool) -> str:
    spawn = json.dumps({"output": "Background process started", "session_id": "proc_x",
                        "notify_on_complete": notify})
    return json.loads(_with_promoted_note(spawn, 9999))["promoted_from_foreground"]


def test_poll_only_note_names_the_wait_action():
    note = _note(notify=False)
    assert 'process(action="wait", session_id=...)' in note
    assert "poll it" not in note
    assert "9999" in note


def test_poll_only_note_states_the_real_wait_bound(monkeypatch):
    """Prism 1d24e0010cc1: one wait call returns after TERMINAL_TIMEOUT, not at process exit."""
    monkeypatch.setenv("TERMINAL_TIMEOUT", "77")
    note = _note(notify=False)
    assert "block until it exits" not in note
    assert "at most 77s" in note
    assert "again" in note and "exited" in note


def test_notify_note_unchanged():
    note = _note(notify=True)
    assert "notify_on_complete=true" in note
