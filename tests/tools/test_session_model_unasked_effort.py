"""session_model forwards only the effort the person named (t_8a0c19d5).

Bug: "switch to opus" and an agent call ``set(model="opus --reasoning high")`` queued
``/model opus --reasoning high --session``: the model guard checked only the model name, so an
effort nobody asked for rode along. Since chat /model refuses any ``--reasoning`` (#1051), a named
value is queued as its own ``/reasoning`` after the switch (t_54fd656c); an unnamed one is dropped
and the result says so; a value the gateway would refuse is refused at once.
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
                                                       _turn_sender_words=(user_text,))}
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
    ("switch to opus, high effort", "opus --reasoning high", ["/model opus --session", "/reasoning high"]),
    ("/model opus --reasoning false", "opus --reasoning false", ["/model opus --session", "/reasoning none"]),
    ("use opus with reasoning disabled", "opus --reasoning disabled", ["/model opus --session", "/reasoning none"]),
    ("opus, reasoning off", "opus --reasoning none", ["/model opus --session", "/reasoning none"]),
    ("switch to opus on anthropic", "opus --provider anthropic", ["/model opus --provider anthropic --session"]),
])
def test_a_named_flag_is_queued_as_its_own_reasoning_command(monkeypatch, said, model, queued):
    # Chat /model refuses --reasoning (#1051): the effort is queued as /reasoning after the switch.
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [queued]
    assert "dropped" not in out["model"]
    assert all("--reasoning" not in cmd for cmd in queued)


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
                                   "opus --reasoning", "opus --reasoning high --reasoning low"])
def test_a_valueless_or_repeated_reasoning_flag_is_refused_at_once(monkeypatch, model):
    runner, out = _set(monkeypatch, "switch to opus on anthropic, high effort", model)
    assert runner.queued == [] and "error" in out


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


@pytest.mark.parametrize("said", ["opus, disable reasoning", "opus with thinking: false"])
def test_disabled_next_to_reasoning_keeps_the_flag(monkeypatch, said):
    runner, out = _set(monkeypatch, said, "opus --reasoning disabled")
    assert runner.queued == [["/model opus --session", "/reasoning none"]]


@pytest.mark.parametrize("said,model", [
    ("switch to opus", "opus --reasoning extra high"),
    ("switch to opus", "opus --reasoning x high"),
    ("switch to opus", "opus --reasoning banana split"),
    ("switch to opus", "opus --reasoning banana"),
    ("switch to opus", "opus --reasoning to"),
    ("switch to opus, banana", "opus --reasoning banana"),
])
def test_a_value_that_is_not_a_level_is_refused_at_once(monkeypatch, said, model):
    # The gateway would refuse it after the reply: the tool must not report it queued.
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == [] and "error" in out


def test_effort_given_twice_is_refused(monkeypatch):
    from gateway.session_context import clear_session_vars, set_session_vars
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner = _Runner("switch to opus, high effort")
    tokens = set_session_vars(session_key="k", cron_session="")
    try:
        with patch("gateway.run._gateway_runner_ref", return_value=runner):
            out = json.loads(registry.dispatch("session_model", {
                "action": "set", "model": "opus --reasoning high", "effort": "high"}))
    finally:
        clear_session_vars(tokens)
    assert runner.queued == [] and "error" in out


@pytest.mark.parametrize("said,model,queued", [
    ("Neon is not wanted, use high effort", "neon", []),
    ("switch to opus. High reasoning is not wanted.", "opus --reasoning high", [["/model opus --session"]]),
    ("switch to opus. High reasoning isn't needed.", "opus --reasoning high", [["/model opus --session"]]),
])
def test_a_denial_after_the_word_is_not_an_ask(monkeypatch, said, model, queued):
    runner, out = _set(monkeypatch, said, model)
    assert runner.queued == queued


def test_opus_not_sonnet_still_asks_for_opus(monkeypatch):
    runner, out = _set(monkeypatch, "opus not sonnet", "opus")
    assert runner.queued == [["/model opus --session"]]


@pytest.mark.parametrize("said", ["Switch to opus, reasoning off", "switch to opus, no reasoning"])
def test_reasoning_off_is_not_consent_to_minimal(monkeypatch, said):
    # Prism da2267f33f0f: on the deferred /reasoning, off/none wording never becomes the minimal level.
    runner, out = _set(monkeypatch, said, "opus --reasoning minimal")
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


def test_minimal_still_names_minimal(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus, minimal effort", "opus --reasoning minimal")
    assert runner.queued == [["/model opus --session", "/reasoning minimal"]]


@pytest.mark.parametrize("value", ["none", "off"])
def test_minimal_is_not_consent_to_reasoning_off(monkeypatch, value):
    # Prism 37c49634b2ea: on the deferred /reasoning, minimal wording never turns reasoning off.
    runner, out = _set(monkeypatch, "switch to opus, minimal effort", f"opus --reasoning {value}")
    assert runner.queued == [["/model opus --session"]]
    assert "dropped" in out["model"]


def test_a_dropped_flag_is_reported_as_typed(monkeypatch):
    runner, out = _set(monkeypatch, "switch to opus", "opus \u2014reasoning high")
    assert runner.queued == [["/model opus --session"]]
    assert out["model"]["dropped"].startswith("\u2014reasoning high")
