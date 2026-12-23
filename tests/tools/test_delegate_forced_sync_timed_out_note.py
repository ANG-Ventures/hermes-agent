"""A background delegate_task that falls back to a synchronous join must not claim a still-running child's result
is included (t_02b39be4, Prism e4e88b25b512 on #757).

Cron, Kanban workers, one-shot chats, ACP and stateless HTTP cannot receive a detached result, so background=true
joins inline. With delegation.child_timeout_seconds set, a child that keeps working past the timeout comes back as
``timed_out_running`` with no summary; the note must name it and point at ``action='list'``.
"""

from __future__ import annotations

import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import agent.subagents.spawn as dt


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)


class _SlowChild:
    """Works until ``release`` is set (reporting activity), then answers. ``hold=False`` answers at once."""

    def __init__(self, hold: bool):
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self._subagent_id = "sa-0-slow"
        self._parent_subagent_id = None
        self._delegate_depth = 1
        self._delegate_role = "leaf"
        self.model = "test/model"
        self.session_id = "sess-slow"
        self.tool_progress_callback = None
        self.finished = threading.Event()

    def get_activity_summary(self):
        return {"api_call_count": 1, "max_iterations": 10, "current_tool": None, "last_activity_ts": time.time()}

    def hard_interrupt(self, message=None, **_kw):
        pass

    def steer(self, text):
        return True

    def close(self):
        pass

    def run_conversation(self, user_message, task_id=None, stream_callback=None, **_kw):
        self.release.wait(30)
        self.finished.set()
        return {"final_response": "slow child real summary", "completed": True, "api_calls": 1}


def _parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "cron_t02b39be4"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._session_db = None
    return parent


def _run_cron_background(monkeypatch, child, timeout_s):
    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None,
             "api_mode": None, "command": None, "args": None}
    monkeypatch.setattr(dt, "_build_child_agent", lambda **kw: child)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: timeout_s)
    dispatched = []
    monkeypatch.setattr("agent.subagents.background.dispatch_async_delegation_batch",
                        lambda *a, **k: dispatched.append(k) or {"status": "dispatched", "delegation_id": "d1"})
    # Cron: async delivery unsupported and no origin session id to wake => forced synchronous join.
    with (
        patch("gateway.session_context.async_delivery_supported", return_value=False),
        patch("agent.subagents.background._current_origin_session_id", return_value=""),
    ):
        out = json.loads(dt.delegate_task(goal="slow work", background=True, parent_agent=_parent()))
    assert dispatched == [], "a cron-bound background call was detached"
    return out


def test_forced_sync_note_names_timed_out_running_child_and_action_list(monkeypatch):
    child = _SlowChild(hold=True)
    try:
        out = _run_cron_background(monkeypatch, child, timeout_s=1.0)
        [entry] = out["results"]
        assert entry["status"] == dt.TIMED_OUT_RUNNING
        note = out["note"]
        assert "result is included above" not in note
        assert "sa-0-slow" in note
        assert "action='list'" in note
        # Nothing delivers a late result in a finite session, so the note must not promise one this turn.
        assert "before this turn ends" not in note
        assert "Nothing delivers their results automatically" in note
        assert "A finite session (cron, one-shot) may end before they finish." in note
    finally:
        child.release.set()
        child.finished.wait(10)


def test_forced_sync_note_unchanged_when_every_child_finished(monkeypatch):
    out = _run_cron_background(monkeypatch, _SlowChild(hold=False), timeout_s=None)
    [entry] = out["results"]
    assert entry["status"] == "completed"
    assert entry["summary"] == "slow child real summary"
    assert out["note"].endswith("SYNCHRONOUSLY and the result is included above.")
