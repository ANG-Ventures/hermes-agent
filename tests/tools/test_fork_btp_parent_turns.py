"""t_6aaf8f33 (owner rule, Discord 1580367785169526917: a requested fork is a real fork or one refusal line).

t_25f1aebb measured a fork off a ONE-turn parent on claude-btpr and claude-btpx-26 running cold with no refusal
(first-call read 0.2049 / 0.1892), and warm (0.97) off a two-turn parent; claude-dtlr and claude-dtlx-22 read warm
at one turn. So on btpr / btpx-N only, a parent with fewer than two finished turns in the fork prefix is refused
``parent_turns``; every other lane is unchanged. Driven through the real fork_eligible and _build_child_agent.
"""
from __future__ import annotations

import pytest

import agent.fork_ext.relay_headers as rh
from tests.tools.test_fork_bridge_lanes import _build, _parent
from tools import delegate_tool_fork as fork

_URLS = {
    "claude-btpr": "http://127.0.0.1:18811/v1",
    "claude-btpx-26": "http://100.96.183.86:3556/v1",
    "claude-dtlr": "http://127.0.0.1:18816/v1",
    "claude-dtlx-22": "http://127.0.0.1:18816/v1",
}
_BTP = ["claude-btpr", "claude-btpx-26"]
_DTL = ["claude-dtlr", "claude-dtlx-22"]


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _rt(provider):
    return {"provider": provider, "base_url": _URLS[provider], "api_mode": "chat_completions",
            "model": "claude-fable-5-2"}


def _eligible(provider, turns, history=None):
    parent = _parent(provider, _URLS[provider], turns=turns)
    try:
        if history is not None:
            parent._session_messages = history
        return fork.fork_eligible(parent, _rt(provider), {})
    finally:
        parent.close()


@pytest.mark.parametrize("provider", _BTP)
def test_btp_one_turn_parent_is_refused_parent_turns(provider):
    assert _eligible(provider, 1) == (False, "parent_turns")


@pytest.mark.parametrize("provider", _BTP)
def test_btp_two_turn_parent_is_eligible(provider):
    assert _eligible(provider, 2) == (True, "")


@pytest.mark.parametrize("provider", _DTL)
def test_dtl_one_turn_parent_is_unchanged_eligible(provider):
    assert _eligible(provider, 1) == (True, "")


@pytest.mark.parametrize("provider", _BTP)
def test_btp_tool_rounds_are_not_turns(provider):
    """One turn with a tool round is still one finished turn: refused."""
    history = [{"role": "user", "content": "u"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                    "function": {"name": "x", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "c1", "content": "r"},
               {"role": "assistant", "content": "a"}]
    assert _eligible(provider, 1, history) == (False, "parent_turns")


@pytest.mark.parametrize("provider", _BTP)
@pytest.mark.parametrize("history", [None, "not-a-list", []], ids=["none", "garbage", "empty"])
def test_btp_parent_with_unknown_turns_is_refused_never_forked(provider, history):
    parent = _parent(provider, _URLS[provider])
    try:
        parent._session_messages = history
        parent.conversation_history = None
        ok, reason = fork.fork_eligible(parent, _rt(provider), {})
        assert ok is False and reason in ("turn_complete", "parent_turns")
    finally:
        parent.close()


@pytest.mark.parametrize("provider", _BTP)
def test_btp_one_turn_fork_builds_no_child_and_returns_the_line(provider, monkeypatch):
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda p: False)
    parent = _parent(provider, _URLS[provider], turns=1)
    try:
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "parent_turns"
        assert str(exc.value).endswith(f" [lane={provider} reason=parent_turns]")
    finally:
        parent.close()
