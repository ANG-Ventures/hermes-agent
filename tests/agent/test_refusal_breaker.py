"""Per-session safeguard-refusal breaker (t_fd224746).

Drives the real turn loop (``AIAgent.run_conversation``) with a mocked provider client that
raises the claude-bpx bridge's safeguard_refusal 400, and counts upstream calls.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import refusal_breaker
from tests.run_agent._run_agent_helpers import _mock_response

TUI_BODY = {"error": {
    "type": "invalid_request_error",
    "code": "safeguard_refusal",
    "message": "the model safeguards flagged this turn; rephrase the request and retry on the same model",
}}

HISTORY = [
    {"role": "user", "content": "earlier question"},
    {"role": "assistant", "content": "earlier answer"},
]


class _APIError(Exception):
    def __init__(self, message, status_code=None, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}
        self.response = SimpleNamespace(headers={})


def _refusal():
    return _APIError(TUI_BODY["error"]["message"], status_code=400, body=TUI_BODY)


@pytest.fixture(autouse=True)
def _clean_breaker():
    refusal_breaker.reset()
    yield
    refusal_breaker.reset()


def _cfg(value=None):
    cfg = {} if value is None else {"fallback": {"refusal_breaker": value}}
    return patch("hermes_cli.config.read_raw_config", return_value=cfg)


def _setup(agent, *, session="sess-A", provider="claude-dtlr", model="claude-fable"):
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent.session_id = session
    agent.provider = provider
    agent.model = model
    agent._fallback_chain = []


def _turn(agent, msg, history, side_effect):
    agent.client.chat.completions.create.reset_mock()
    agent.client.chat.completions.create.side_effect = side_effect
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation(msg, conversation_history=list(history))
    return result, agent.client.chat.completions.create.call_count


def test_two_refusals_then_third_turn_makes_no_upstream_call(agent):
    _setup(agent)
    with _cfg():
        r1, c1 = _turn(agent, "one", HISTORY, [_refusal()])
        r2, c2 = _turn(agent, "two", HISTORY, [_refusal()])
        r3, c3 = _turn(agent, "three", HISTORY, [_refusal()])
    assert (c1, c2, c3) == (1, 1, 0)
    assert r1.get("error_code") == r2.get("error_code") == "safeguard_refusal"
    assert not r1.get("refusal_breaker") and not r2.get("refusal_breaker")
    assert r3["final_response"] == refusal_breaker.NOTICE
    assert r3["failed"] is True and r3["refusal_breaker"] is True
    assert r3["failure_reason"] == "content_policy_blocked"


def test_history_extending_the_refused_prefix_stays_blocked(agent):
    # The refused content stays in the history: later turns append to it and stay blocked.
    _setup(agent)
    grown = HISTORY + [{"role": "user", "content": "two"}, {"role": "assistant", "content": "x"}]
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        _, c3 = _turn(agent, "three", grown, [_refusal()])
    assert c3 == 0


@pytest.mark.parametrize("changed", [
    [],                                                       # /new-style empty history
    HISTORY[:1],                                              # /undo: shorter than the prefix
    [{"role": "user", "content": "[compressed summary]"}],    # /compress: rewritten prefix
], ids=["new", "undo", "compress"])
def test_history_change_reopens(agent, changed):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        r3, c3 = _turn(agent, "three", changed, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1
    assert r3["final_response"] == "ok"


def test_other_model_on_same_session_unaffected(agent):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        agent.provider, agent.model = "claude-alx-0", "claude-opus-5-5"
        r3, c3 = _turn(agent, "three", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1 and r3["final_response"] == "ok"


def test_other_session_same_model_unaffected(agent):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        agent.session_id = "sess-B"
        _, c3 = _turn(agent, "three", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1


def test_upstream_answer_between_refusals_resets_count(agent):
    # Not consecutive: refusal, answer, refusal -> still one free retry left.
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "ok", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
        _turn(agent, "two", HISTORY, [_refusal()])
        _, c4 = _turn(agent, "three", HISTORY, [_refusal()])
    assert c4 == 1


def test_expires_after_six_hours(agent, monkeypatch):
    _setup(agent)
    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        now[0] += refusal_breaker.EXPIRY_S - 1
        _, blocked = _turn(agent, "three", HISTORY, [_refusal()])
        now[0] += refusal_breaker.EXPIRY_S
        _, reopened = _turn(agent, "four", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert (blocked, reopened) == (0, 1)


def test_switch_off_matches_today(agent):
    _setup(agent)
    with _cfg(False):
        results = [_turn(agent, m, HISTORY, [_refusal()]) for m in ("one", "two", "three", "four")]
    assert [c for _, c in results] == [1, 1, 1, 1]
    assert all(r.get("error_code") == "safeguard_refusal" and "refusal_breaker" not in r for r, _ in results)
    assert not refusal_breaker._entries


def test_switch_off_result_identical_to_breaker_free_refusal(agent):
    # Off: the third turn's result is the same dict a first refusal produces (today's shape).
    _setup(agent)
    with _cfg(False):
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        r_off, _ = _turn(agent, "three", HISTORY, [_refusal()])
    refusal_breaker.reset()
    with _cfg():
        r_first, _ = _turn(agent, "three", HISTORY, [_refusal()])
    strip = lambda r: {k: v for k, v in r.items() if k not in ("messages", "turn_id")}  # noqa: E731
    assert strip(r_off) == strip(r_first)


def test_non_refusal_400_never_arms(agent):
    _setup(agent)
    body = {"error": {"message": "bad request: something else", "type": "invalid_request_error"}}

    def _plain():
        return _APIError(body["error"]["message"], status_code=400, body=body)

    with _cfg():
        counts = [_turn(agent, m, HISTORY, [_plain()] * 5)[1] for m in ("one", "two", "three")]
    assert all(c >= 1 for c in counts)
    assert not refusal_breaker._entries
