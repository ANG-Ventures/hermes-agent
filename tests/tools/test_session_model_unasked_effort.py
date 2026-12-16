"""session_model forwards only the effort the person named (t_8a0c19d5).

Bug: "switch to opus" and an agent call ``set(model="opus --reasoning high")`` queued
``/model opus --reasoning high --session``: the model guard checked only the model name, so an
effort nobody asked for rode along. The ``--reasoning`` value is now forwarded only when the
person's message names it, exactly as typed; otherwise it is dropped and the result says so.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools import session_model_tool  # noqa: F401  (registers the tool)
from tools.registry import registry


class _Runner:
    def __init__(self, user_text):
        self._gateway_loop = None
        self._running_agents = {"k": SimpleNamespace(_turn_user_row={"content": user_text})}
        self.previewed, self.queued = [], []

    def _preview_agent_model_switch(self, key, model):
        self.previewed.append(model)
        return SimpleNamespace(target_provider="anthropic", new_model="claude-opus", warning_message=None), None

    def _queue_agent_route_request(self, key, commands, user_id=""):
        self.queued.append(commands)
        return None


def _set(monkeypatch, user_text, model):
    from gateway.session_context import clear_session_vars, set_session_vars
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _Runner(user_text)
    tokens = set_session_vars(session_key="k", cron_session="")
    try:
        with patch("gateway.run._gateway_runner_ref", return_value=runner):
            out = json.loads(registry.dispatch("session_model", {"action": "set", "model": model}))
    finally:
        clear_session_vars(tokens)
    return runner, out


def test_model_only_request_drops_an_unasked_reasoning_flag(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus", "opus --reasoning high")
    assert runner.queued == [["/model opus --session"]]
    assert runner.previewed == ["opus"]
    assert "--reasoning high" in out["model"]["dropped"]


@pytest.mark.parametrize("said,model,queued", [
    ("switch to opus, high effort", "opus --reasoning high", "/model opus --reasoning high --session"),
    ("/model opus --reasoning false", "opus --reasoning false", "/model opus --reasoning false --session"),
    ("use opus with reasoning disabled", "opus --reasoning disabled", "/model opus --reasoning disabled --session"),
    ("opus, reasoning off", "opus --reasoning none", "/model opus --reasoning none --session"),
    ("switch to opus on anthropic", "opus --provider anthropic", "/model opus --provider anthropic --session"),
])
def test_a_named_flag_is_forwarded_as_typed(monkeypatch, said, model, queued):
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [[queued]]
    assert "dropped" not in out["model"]


def test_a_negated_effort_is_not_named(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus, not high effort", "opus --reasoning high")
    assert runner.queued == [["/model opus --session"]]
