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


@pytest.mark.parametrize("said,model", [
    ("switch to opus, extra high effort", "opus --reasoning high"),
    ("switch to opus, x high effort", "opus --reasoning high"),
    ("switch to opus, ultra fast", "opus --reasoning ultra"),
])
def test_a_known_level_matches_only_its_guarded_words(monkeypatch, said, model):
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


@pytest.mark.parametrize("model", ["opus --reasoning --provider anthropic", "opus \u2014reasoning --provider anthropic"])
def test_a_valueless_reasoning_flag_is_forwarded_with_the_next_token(monkeypatch, model):
    runner, out = _set(monkeypatch, "switch to opus", model)
    assert runner.queued == [[f"/model {model} --session"]]
    assert "dropped" not in out["model"]


@pytest.mark.parametrize("value", ["off", "false"])
def test_turn_off_fast_is_not_reasoning_off(monkeypatch, value):
    runner, out = _set(monkeypatch, "switch to opus and turn off fast", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session"]]
    assert out["model"]["dropped"].startswith(f"--reasoning {value}")


@pytest.mark.parametrize("value", ["off", "false"])
def test_reasoning_off_and_false_are_kept_alike(monkeypatch, value):
    runner, out = _set(monkeypatch, "opus, reasoning off", f"opus --reasoning {value}")
    assert runner.queued == [[f"/model opus --reasoning {value} --session"]]


@pytest.mark.parametrize("value", ["none", "false", "disabled"])
def test_disabled_about_another_setting_is_not_reasoning_off(monkeypatch, value):
    runner, out = _set(monkeypatch, "Switch to opus; fast mode is disabled.", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


@pytest.mark.parametrize("said", ["opus, disable reasoning", "opus with thinking: false"])
def test_disabled_next_to_reasoning_keeps_the_flag(monkeypatch, said):
    runner, out = _set(monkeypatch, said, "opus --reasoning disabled")
    assert runner.queued == [["/model opus --reasoning disabled --session"]]


@pytest.mark.parametrize("said,model", [
    ("switch to opus", "opus --reasoning extra high"),
    ("switch to opus", "opus --reasoning x high"),
    ("switch to opus", "opus --reasoning banana split"),
    ("switch to opus", "opus --reasoning banana"),
    ("switch to opus", "opus --reasoning to"),
    ("switch to opus, banana", "opus --reasoning banana"),
])
def test_a_value_that_is_not_a_level_is_forwarded_untouched(monkeypatch, said, model):
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [[f"/model {model} --session"]]
    assert "dropped" not in out["model"]


def test_a_dropped_flag_is_reported_as_typed(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus", "opus \u2014reasoning high")
    assert runner.queued == [["/model opus --session"]]
    assert out["model"]["dropped"].startswith("\u2014reasoning high")
