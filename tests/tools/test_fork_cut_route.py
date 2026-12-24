"""t_61eb98ce: a fork after an in-turn model fallback is refused, never run cold on another model.

Live case (12-10 15:03 PT, claude-fable-5-2 out of capacity): the parent fell back to claude-opus-5-5
mid-turn; a fork cut at its last FINISHED turn (cached under fable) ran on opus and read 16,372 of
424,849. The cut's call is the blackbox record (``parent_facts``); the parent's calls here are recorded
through the real ``observe_call``, so the test reads the same record the gate does.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import agent.fork_ext.relay_headers as rh
from agent.usage_pricing import CanonicalUsage
from plugins.blackbox.fork_floor import observe_call
from agent.subagents import spawn as dt
from tools import delegate_tool_fork as fork

_URL = "http://127.0.0.1:18818/anthropic"
_FABLE, _OPUS = "claude-fable-5-2", "claude-opus-5-5"
_NOW = 1_000_000.0 + 60
_NEW_TEXT = "; drop the override to fork, or report this line; a brief-only child only when the person asked for one by name"


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", {"claude-alr": _URL}.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _parent():
    return SimpleNamespace(
        provider="claude-alr", base_url=_URL, _anthropic_base_url=_URL, api_mode="anthropic_messages",
        model=_FABLE, _delegate_depth=0, side_agent=False, last_served_by="sub-vps-12", last_served_at=1_000_000.0,
        _cache_ttl="1h", _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        session_id="sid-parent", _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])


def _call(parent, turn, model, seat, provider="claude-alr"):
    """One served main-lane call, as the parent's turn loop records it."""
    parent._current_turn_id = turn
    parent.model, parent.provider, parent.last_served_by = model, provider, seat
    observe_call(parent, ts=1_000_000.0, provider=provider, seat=seat, model=model,
                 usage=CanonicalUsage(input_tokens=10, cache_read_tokens=1000))


def _rt(parent):
    return {"provider": parent.provider, "base_url": _URL, "api_mode": "anthropic_messages", "model": parent.model}


def _fell_back_mid_turn():
    p = _parent()
    _call(p, "t1", _FABLE, "sub-vps-12")          # the finished turn the fork is cut at
    _call(p, "t2", _FABLE, "sub-vps-12")          # this turn's first call, on fable
    _call(p, "t2", _OPUS, "sub-vps-25")           # capacity fallback inside the turn
    return p


def test_fork_after_an_in_turn_fallback_is_refused():
    p = _fell_back_mid_turn()
    # On main this was (True, ""): the child ran on opus/sub-vps-25 over a prefix cached on fable.
    assert fork.fork_eligible(p, _rt(p), {}, now=_NOW) == (False, "cut_route_unservable")


def test_refused_fork_builds_no_child_and_makes_no_call(monkeypatch):
    p = _fell_back_mid_turn()
    p.__dict__.update(api_key="k", reasoning_config=None, _fallback_chain=[], request_overrides={}, _client_kwargs={},
                      enabled_toolsets=["file"], _cached_system_prompt_static="SYS", tools=[], max_tokens=None,
                      ephemeral_system_prompt=None, prefill_messages=None, last_served_at=time.time())   # warm now
    constructed: list = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kw: constructed.append(kw))
    with pytest.raises(fork.ForkRefused) as exc:
        dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=3,
                              task_count=1, parent_agent=p, inherit_context=True)
    assert exc.value.reason == "cut_route_unservable"
    assert str(exc.value).endswith(_NEW_TEXT + " [lane=claude-alr reason=cut_route_unservable]")
    assert constructed == []   # no child, so no first call (no probe call either)


def test_same_parent_forks_on_opus_once_its_turn_ends_on_opus():
    p = _fell_back_mid_turn()
    _call(p, "t3", _OPUS, "sub-vps-25")           # next turn: its first call and the cut are both opus
    assert fork.fork_eligible(p, _rt(p), {}, now=_NOW) == (True, "")
    p2 = _fell_back_mid_turn()
    p2._current_turn_id = "t3"                    # next turn, no call yet: the cut is t2's last call (opus)
    assert fork.fork_eligible(p2, _rt(p2), {}, now=_NOW) == (True, "")


def test_no_fallback_forks_as_on_main():
    p = _parent()
    _call(p, "t1", _FABLE, "sub-vps-12")
    _call(p, "t2", _FABLE, "sub-vps-12")
    _call(p, "t2", _FABLE, "sub-vps-12")
    assert fork.fork_eligible(p, _rt(p), {}, now=_NOW) == (True, "")
    assert fork.fork_eligible(_parent(), _rt(_parent()), {}, now=_NOW) == (True, "")   # no record at all


def test_a_switch_at_the_turn_boundary_is_not_refused():
    """This turn's first call ran on the new route and cached the same rows there (the Studio's
    seat-only moves read warm, 4 of 4 in 7 days), so neither a seat move nor a route change made
    before the turn's first call refuses the fork."""
    p = _parent()
    _call(p, "t1", _OPUS, "sub-vps-12")
    _call(p, "t2", _FABLE, "sub-vps-14")          # restored to fable at the turn start, another seat
    _call(p, "t2", _FABLE, "sub-vps-14")
    assert fork.fork_eligible(p, _rt(p), {}, now=_NOW) == (True, "")
    q = _parent()
    _call(q, "t1", _FABLE, "sub-vps-12")
    _call(q, "t2", _FABLE, "sub-vps-14")          # seat moved, same model and lane
    assert fork.fork_eligible(q, _rt(q), {}, now=_NOW) == (True, "")


def test_a_failed_first_attempt_then_a_served_fallback_forks():
    """Prism b28b9c2b2b4a: t2's first fable request fails 503 (no usage, as _record_failed_api_call
    records it); opus serves that same first round with a cache write, so the fork reads warm on opus."""
    p = _parent()
    _call(p, "t1", _FABLE, "sub-vps-12")
    p._current_turn_id = "t2"
    observe_call(p, ts=1_000_000.0, provider="claude-alr", seat="sub-vps-12", model=_FABLE, usage=None)
    p.model, p.last_served_by = _OPUS, "sub-vps-25"
    observe_call(p, ts=1_000_000.0, provider="claude-alr", seat="sub-vps-25", model=_OPUS,
                 usage=CanonicalUsage(input_tokens=10, cache_write_tokens=1000))
    assert fork.fork_eligible(p, _rt(p), {}, now=_NOW) == (True, "")


def test_lane_fallback_inside_the_turn_is_refused():
    p = _parent()
    _call(p, "t1", _FABLE, "sub-vps-12")
    _call(p, "t2", _FABLE, "sub-vps-12")
    _call(p, "t2", _FABLE, "sub-vps-3", provider="claude-apr")
    p.base_url = p._anthropic_base_url = "http://127.0.0.1:18810/anthropic"
    rh.reset_affinity_relay_origins()
    rt = {"provider": "claude-apr", "base_url": p.base_url, "api_mode": "anthropic_messages", "model": _FABLE}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(rh, "_provider_base_url", {"claude-alr": _URL, "claude-apr": p.base_url}.get)
        rh.reset_affinity_relay_origins()
        assert fork.fork_eligible(p, rt, {}, now=_NOW) == (False, "cut_route_unservable")


def test_every_refusal_line_carries_the_new_text():
    for reason in fork.REFUSAL_REASONS:
        assert fork.refusal_line(reason).endswith(_NEW_TEXT)
        assert "without inherit_context" not in fork.refusal_line(reason, "claude-alr")
    assert str(fork.ForkPinRefused("drain", lane="claude-alr")).endswith(_NEW_TEXT + " [lane=claude-alr reason=pin_refused]")
