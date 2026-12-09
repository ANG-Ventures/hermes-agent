"""A cold TUI/Desktop resume keeps each model row's stored timestamp, so a stale high-risk confirmation is
expired in the first request after the resume (F55 finding 2 on hermes-agent#794).

Covers every model-history load path: ``_Resume.restore`` (regular, omit-messages) and the deferred hydration
worker over ``_load_resume_transcript`` (regular, model-only, size-limit fallback).
"""

import json
import threading
import time

import pytest

from agent.replay_cleanup import _EXPIRED_CONFIRMATION_SENTINEL as SENTINEL
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_context import build_api_messages
from tui_gateway import methods_session, server
from hermes_state import SessionDB, SessionResumeTooLargeError

CONFIRMATION = "confirm shutdown"
PATHS = ["restore", "restore-omit", "hydrate", "hydrate-model-only", "hydrate-size-fallback"]


class _SendAgent:
    api_mode = "chat_completions"
    provider = "custom"
    ephemeral_system_prompt = None
    _compression_warning = None

    def __init__(self, now):
        self._current_turn_timestamp = now

    @staticmethod
    def _copy_reasoning_content_for_api(_source, _target):
        return None

    @staticmethod
    def _should_sanitize_tool_calls():
        return False


class _NoTimestampDB:
    """A store whose rows carry no timestamp (the column is NOT NULL today, so this stands in for a legacy or
    foreign row): the loaders must not fabricate one, and expiry must leave the row alone."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    @staticmethod
    def _strip(rows):
        return [{k: v for k, v in m.items() if k != "timestamp"} for m in rows]

    def get_messages_as_conversation(self, *args, **kwargs):
        return self._strip(self._db.get_messages_as_conversation(*args, **kwargs))

    def get_resume_conversations(self, *args, **kwargs):
        model, display = self._db.get_resume_conversations(*args, **kwargs)
        return self._strip(model), display


def _persist(tmp_path, age):
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="tui")
    now = time.time()
    db.append_message("s1", "user", "please shut the host down", timestamp=now - 7200)
    db.append_message("s1", "assistant", "That is destructive. Reply with the confirmation phrase to proceed.", timestamp=now - 7199)
    db.append_message("s1", "user", CONFIRMATION, timestamp=now - age)
    db.append_message("s1", "assistant", "Acknowledged.", timestamp=now - age + 1)
    return db


def _resume_history(db, path, monkeypatch):
    """The model-fed history the session record holds after a cold resume via ``path``."""
    if path.startswith("restore"):
        ctx = methods_session._Resume.__new__(methods_session._Resume)
        ctx.db, ctx.target, ctx.omit_messages = db, "s1", path == "restore-omit"
        model, _display, _raw = ctx.restore()
        return model
    if path == "hydrate-size-fallback":
        def too_large(_sid):
            raise SessionResumeTooLargeError("forced")
        monkeypatch.setattr(db, "assert_resume_safe", too_large, raising=False)
    monkeypatch.setattr(server, "_emit", lambda *args: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda *args: None)
    monkeypatch.setattr(server, "_maybe_schedule_auto_continue", lambda *args: None)
    session = {"history": [], "history_lock": threading.RLock(), "resume_hydrating": True,
               "resume_history_ready": threading.Event(), "agent_ready": threading.Event(),
               "resume_message_count": 0}
    monkeypatch.setitem(server._sessions, "hydrating", session)
    server._schedule_resume_hydration("hydrating", "s1", db, model_history_only=path == "hydrate-model-only")
    assert session["resume_history_ready"].wait(5)
    assert "resume_history_error" not in session, session.get("resume_history_error")
    return session["history"]


def _first_request_wire(history):
    """Wire bytes of the first request after the resume: a casual follow-up on the restored history."""
    messages = list(history) + [{"role": "user", "content": "are you there?"}]
    request, _ = build_api_messages(
        _SendAgent(time.time()), messages, current_turn_user_idx=len(messages) - 1,
        ext_prefetch_cache="", plugin_user_context="", moa_config=None, active_system_prompt="")
    return json.dumps(ChatCompletionsTransport().convert_messages(request))


@pytest.mark.parametrize("path", PATHS)
def test_stale_confirmation_expires_in_first_request_after_resume(tmp_path, monkeypatch, path):
    db = _persist(tmp_path, age=3600)
    try:
        history = _resume_history(db, path, monkeypatch)
        users = [m for m in history if m["role"] == "user"]
        assert users[-1]["content"] == SENTINEL
        assert all("timestamp" in m for m in history)
        wire = _first_request_wire(history)
        assert CONFIRMATION not in wire and SENTINEL in wire
        assert '"timestamp"' not in wire
    finally:
        db.close()


@pytest.mark.parametrize("path", PATHS)
def test_fresh_confirmation_is_kept_after_resume(tmp_path, monkeypatch, path):
    db = _persist(tmp_path, age=5)
    try:
        history = _resume_history(db, path, monkeypatch)
        assert [m for m in history if m["role"] == "user"][-1]["content"] == CONFIRMATION
        wire = _first_request_wire(history)
        assert CONFIRMATION in wire and SENTINEL not in wire
    finally:
        db.close()


@pytest.mark.parametrize("path", PATHS)
def test_confirmation_without_stored_timestamp_is_kept_after_resume(tmp_path, monkeypatch, path):
    real = _persist(tmp_path, age=3600)
    db = _NoTimestampDB(real)
    try:
        history = _resume_history(db, path, monkeypatch)
        assert [m for m in history if m["role"] == "user"][-1]["content"] == CONFIRMATION
        assert not any("timestamp" in m for m in history)
        assert CONFIRMATION in _first_request_wire(history)
    finally:
        real.close()
