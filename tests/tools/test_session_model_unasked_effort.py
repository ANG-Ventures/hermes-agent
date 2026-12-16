"""session_model forwards only the effort the person named (t_8a0c19d5).

Bug: "switch to opus" and an agent call ``set(model="opus --reasoning high")`` queued
``/model opus --reasoning high --session``: the model guard checked only the model name, so an
effort nobody asked for rode along. The ``--reasoning`` value is now forwarded only when the
person's message names it; otherwise it is dropped and the result says so. Since chat /model
refuses any --reasoning (t_d61d063b), a named value is queued as its own ``/reasoning`` after the
``/model`` (t_54fd656c), and a value that is not a level is refused before anything is queued.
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
        self._running_agents = {"k": SimpleNamespace(_turn_user_row={"content": user_text},
                                                     _gateway_opener_consent=("u1", user_text))}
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
    tokens = set_session_vars(session_key="k", cron_session="", user_id="u1")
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


# Chat /model refuses any --reasoning (t_d61d063b): a named flag is queued as its own /reasoning (t_54fd656c).
@pytest.mark.parametrize("said,model,queued", [
    ("switch to opus, high effort", "opus --reasoning high", ["/model opus --session", "/reasoning high"]),
    ("/model opus --reasoning false", "opus --reasoning false", ["/model opus --session", "/reasoning none"]),
    ("use opus with reasoning disabled", "opus --reasoning disabled", ["/model opus --session", "/reasoning none"]),
    ("opus, reasoning off", "opus --reasoning none", ["/model opus --session", "/reasoning none"]),
    ("switch to opus on anthropic", "opus --provider anthropic", ["/model opus --provider anthropic --session"]),
])
def test_a_named_flag_is_queued_as_its_own_reasoning_command(monkeypatch, said, model, queued):
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [queued]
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


@pytest.mark.parametrize("model", ["opus --reasoning --provider anthropic", "opus \u2014reasoning --provider anthropic",
                                   "opus --reasoning"])
def test_a_valueless_reasoning_flag_is_refused_at_once(monkeypatch, model):
    runner, out = _set(monkeypatch, "switch to opus", model)
    assert "needs a level" in out["error"] and runner.queued == []


@pytest.mark.parametrize("value", ["off", "false"])
def test_turn_off_fast_is_not_reasoning_off(monkeypatch, value):
    runner, out = _set(monkeypatch, "switch to opus and turn off fast", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session"]]
    assert out["model"]["dropped"].startswith(f"--reasoning {value}")


@pytest.mark.parametrize("value", ["off", "false"])
def test_reasoning_off_and_false_are_kept_alike(monkeypatch, value):
    runner, out = _set(monkeypatch, "opus, reasoning off", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session", "/reasoning none"]]


@pytest.mark.parametrize("value", ["none", "false", "disabled"])
def test_disabled_about_another_setting_is_not_reasoning_off(monkeypatch, value):
    runner, out = _set(monkeypatch, "Switch to opus; fast mode is disabled.", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


@pytest.mark.parametrize("said", ["opus, disable reasoning", "opus with thinking: false",
                                  # Prism f42d91446531 (#1040): linking words keep the typed disable.
                                  "switch to opus, reasoning should be disabled", "use opus; reasoning is disabled",
                                  "switch to opus and reasoning must be off"])
def test_disabled_next_to_reasoning_keeps_the_flag(monkeypatch, said):
    runner, out = _set(monkeypatch, said, "opus --reasoning disabled")
    assert runner.queued == [["/model opus --session", "/reasoning none"]]


@pytest.mark.parametrize("said", ["switch to opus, reasoning should not be disabled", "use opus; reasoning is not disabled",
                                  "switch to opus, reasoning shouldn't be disabled"])
def test_negated_disable_drops_the_flag(monkeypatch, said):
    runner, out = _set(monkeypatch, said, "opus --reasoning disabled")
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


@pytest.mark.parametrize("said,model", [
    ("switch to opus", "opus --reasoning extra high"),
    ("switch to opus", "opus --reasoning x high"),
    ("switch to opus", "opus --reasoning banana split"),
    ("switch to opus", "opus --reasoning banana"),
    ("switch to opus", "opus --reasoning to"),
    ("switch to opus, banana", "opus --reasoning banana"),
])
def test_a_value_that_is_not_a_level_is_refused_at_once(monkeypatch, said, model):
    runner, out = _set(monkeypatch, said, model)
    assert out.get("error") and runner.queued == []


def test_a_dash_flag_is_read_as_the_flag(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus", "opus \u2014reasoning high")
    assert runner.queued == [["/model opus --session"]]
    assert out["model"]["dropped"].startswith("--reasoning high")


@pytest.mark.parametrize("model", ["opus \u2014once", "opus \u2013global", "opus --once"])
def test_a_dash_scope_flag_is_refused(monkeypatch, model):
    # The gateway parser reads an em/en dash before a flag as "--": "\u2014once" is a once pick.
    runner, out = _set(monkeypatch, "switch to opus", model)
    assert "this session only" in out["error"] and runner.queued == []


def test_effort_given_twice_is_refused(monkeypatch):
    from gateway.session_context import clear_session_vars, set_session_vars
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _Runner("switch to opus, high effort")
    tokens = set_session_vars(session_key="k", cron_session="", user_id="u1")
    try:
        with patch("gateway.run._gateway_runner_ref", return_value=runner):
            out = json.loads(registry.dispatch("session_model", {"action": "set", "model": "opus --reasoning high",
                                                                 "effort": "high"}))
    finally:
        clear_session_vars(tokens)
    assert "give the effort once" in out["error"] and runner.queued == []
