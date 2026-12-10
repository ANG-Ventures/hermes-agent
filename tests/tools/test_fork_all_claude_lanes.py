"""t_ffb9bf3e (owner, Discord 1580407790906908744: forks on every Claude lane; probe t_e28fcebd).

Per lane: the eligibility verdict, the seat the parent records, and what the fork child sends.
- claude-apx-N: a direct seat proxy is ONE seat (the box). It sends no x-pool-served-by, so the
  seat comes from the lane name; no pin header is ever sent (the box cannot serve another seat).
- claude-elr: the credit relay names its key ``credit:<persona>`` and binds a key to
  x-hermes-session; the parent sends its own session id, a fork child sends its PARENT's.
- the bridge lanes (dlr / bpr tui: claude-dtlr, its faces, claude-dtlx-N, claude-btpr) stay
  refused with their own reason: the bridge has one fork key per parent, not one per child.
Regression arm: claude-alr, claude-apr and a pinned claude-alx face keep their verdict, seat and
headers. URLs are the live PROVIDER_REGISTRY values (as in tests/agent/test_pool_affinity_call_site.py).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import agent.fork_ext.relay_headers as rh
from tools import delegate_tool_fork as fork

_LIVE_URLS = {
    "claude-apr": "http://127.0.0.1:18810/anthropic",
    "claude-alr": "http://127.0.0.1:18818/anthropic",
    "claude-alrs": "http://127.0.0.1:18818/anthropic",
    "claude-alrf": "http://127.0.0.1:18818/face/claude-alrf/anthropic",
    "claude-elr": "http://127.0.0.1:18821/face/claude-elr/anthropic",
    "claude-dtlr": "http://127.0.0.1:18816/v1",
    "claude-dtlrs": "http://127.0.0.1:18816/v1",
    "claude-dtlrf": "http://127.0.0.1:18816/face/claude-dtlrf/v1",
    "claude-btpr": "http://127.0.0.1:18811/v1",
    "claude-bpr-tui": "http://127.0.0.1:18811/v1",
    "claude-bpr": "http://127.0.0.1:18811/v1",
}
_APX16 = ("claude-apx-16", "http://100.122.28.39:18801/anthropic")
_APX0 = ("claude-apx-0", "http://127.0.0.1:18801/anthropic")
_ELR = ("claude-elr", _LIVE_URLS["claude-elr"])
_ALR = ("claude-alr", _LIVE_URLS["claude-alr"])
_APR = ("claude-apr", _LIVE_URLS["claude-apr"])
_ALX = ("claude-alx-0", _LIVE_URLS["claude-alr"])
_MODEL = "claude-fable-5-2"
_NOW = 1_000_000.0 + 60
_BRIDGE_LINE = ("fork refused: forks are not possible on this lane: the bridge has one fork key per parent "
                "(<parent>-review, shared with the background review), not one per child; "
                "call delegate_task without inherit_context and write the brief")


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _LIVE_URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _agent(provider, url, api_mode="anthropic_messages", seat="sub-vps-16", **kw):
    a = SimpleNamespace(
        provider=provider, base_url=url, _anthropic_base_url=url, api_mode=api_mode,
        model=_MODEL, _delegate_depth=0, side_agent=False, last_served_by=seat, last_served_at=1_000_000.0,
        _cache_ttl="1h", _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        session_id="sid-parent", _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def _rt(provider, url, api_mode="anthropic_messages"):
    return {"provider": provider, "base_url": url, "api_mode": api_mode, "model": _MODEL}


# ── verdicts ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lane,seat", [
    (_APX16, "sub-vps-16"), (_APX0, "local"), (_ELR, "credit:sub-vps-6"), (_ELR, "credit:local"),
    # regression arm: the lanes that forked before keep forking
    (_ALR, "sub-vps-16"), (_APR, "sub-vps-3"), (_ALX, "sub-vps-0"),
])
def test_lane_is_fork_eligible_with_its_seat(lane, seat):
    assert fork.fork_eligible(_agent(*lane, seat=seat), _rt(*lane), {}, now=_NOW) == (True, "")


@pytest.mark.parametrize("parent,rt", [
    (_APX16, ("claude-apx-16", "http://100.110.132.0:18801/anthropic")),   # another box = another seat
    (_APX16, ("claude-apx-3", _APX16[1])),                                  # another lane name
    (_ELR, ("claude-elr", "http://127.0.0.1:18829/face/claude-elr/anthropic")),  # another relay
    (("claude-elx-6", "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"),) * 2,   # elx-N: not admitted here
    (("claude-apx-16", None), ("claude-apx-16", None)),                     # no origin: fails closed
])
def test_admitted_lanes_still_need_the_same_lane_and_origin(parent, rt):
    assert fork.fork_eligible(_agent(*parent), _rt(*rt), {}, now=_NOW) == (False, "same_lane")


@pytest.mark.parametrize("lane,seat", [
    (_ELR, "sub-vps-6-but:bad"), (_ELR, "credit:other-6"), (_ELR, None),
    (_ALR, "credit:sub-vps-6"), (_APX16, "credit:sub-vps-16"),   # the credit seat form is elr's only
])
def test_seat_outside_the_lane_form_is_seat_known(lane, seat):
    assert fork.fork_eligible(_agent(*lane, seat=seat), _rt(*lane), {}, now=_NOW) == (False, "seat_known")


@pytest.mark.parametrize("provider,url", [
    ("claude-dtlr", _LIVE_URLS["claude-dtlr"]), ("claude-dtlrs", _LIVE_URLS["claude-dtlrs"]),
    ("claude-dtlrf", _LIVE_URLS["claude-dtlrf"]), ("claude-dtlx-3", _LIVE_URLS["claude-dtlr"]),
    ("claude-btpr", _LIVE_URLS["claude-btpr"]),
])
def test_bridge_lane_is_refused_with_its_reason_and_line(provider, url):
    parent = _agent(provider, url, api_mode="chat_completions", seat="sub-vps-5")
    assert fork.fork_eligible(parent, _rt(provider, url, "chat_completions"), {}, now=_NOW) == (False, "bridge_fork_key")
    assert fork.refusal_line("bridge_fork_key") == _BRIDGE_LINE


def test_bpr_bridge_pool_keeps_same_lane():
    """claude-bpr keeps its own opt-in bridge lane (excluded from the lane relay): unchanged."""
    p = _agent("claude-bpr", _LIVE_URLS["claude-bpr"], api_mode="chat_completions")
    assert fork.fork_eligible(p, _rt("claude-bpr", _LIVE_URLS["claude-bpr"], "chat_completions"), {}, now=_NOW) \
        == (False, "same_lane")


# ── the seat the parent records ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("lane,headers,seat", [
    (_APX16, {}, "sub-vps-16"),                                  # apx sends no served-by: the box is the seat
    (_APX16, {"x-pool-served-by": "sub-vps-9"}, "sub-vps-16"),   # and a stray header cannot move it
    (_APX0, {}, "local"),
    (_ELR, {"x-pool-served-by": "credit:sub-vps-6"}, "credit:sub-vps-6"),
    (_ALR, {"x-pool-served-by": "sub-vps-16"}, "sub-vps-16"),    # regression arm
    (_ALX, {"x-pool-served-by": "sub-vps-0"}, "sub-vps-0"),
])
def test_main_turn_records_the_lane_seat(lane, headers, seat):
    agent = _agent(*lane, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, lane[0], headers)
    assert agent.last_served_by == seat and isinstance(agent.last_served_at, float)


@pytest.mark.parametrize("lane,headers", [
    (_ELR, {"x-pool-served-by": "sub-vps-6:x"}), (_ELR, {}),
    (("claude-dtlr", _LIVE_URLS["claude-dtlr"]), {"x-pool-served-by": "sub-vps-5"}),   # unchanged: not recorded
    (_APX16, None),
])
def test_main_turn_without_a_lane_seat_records_nothing(lane, headers):
    agent = _agent(*lane, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, lane[0], headers)
    assert agent.last_served_by is None and agent.last_served_at is None


def test_a_call_on_another_provider_does_not_record_an_apx_seat():
    """The seat-from-name rule reads the CALL's provider and needs it to be the agent's own."""
    agent = _agent(*_ALR, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, "claude-apx-16", {})
    assert agent.last_served_by is None


# ── what goes on the wire ────────────────────────────────────────────────────────────────

def test_elr_parent_sends_its_session_and_fork_child_sends_the_parents():
    parent = _agent(*_ELR, session_id="sid-parent")
    child = _agent(*_ELR, session_id="sid-child", _parent_session_id="sid-parent", _context_inherited="fork")
    fresh = _agent(*_ELR, session_id="sid-fresh", _parent_session_id="sid-parent", _context_inherited=None)
    assert rh._pool_affinity_headers(parent) == {"x-hermes-session": "sid-parent"}
    assert rh._pool_affinity_headers(child) == {"x-hermes-session": "sid-parent"}
    assert rh._pool_affinity_headers(fresh) == {"x-hermes-session": "sid-fresh"}   # a brief-only child: its own


def test_apx_sends_no_routing_header_and_drops_the_fork_pin():
    """The box is the seat: no session header, and the one-shot pin never leaves (pooled names only)."""
    child = _agent(*_APX16, _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-16"})
    assert rh._pool_affinity_headers(child) == {}
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is False


def test_regression_alr_headers_and_fork_pin_unchanged():
    child = _agent(*_ALR, session_id="sid-child", _parent_session_id="sid-parent", _context_inherited="fork",
                   _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-16"})
    hdr = rh._pool_affinity_headers(child)
    assert hdr["x-hermes-session"] == "sid-child" and "x-hermes-lane" in hdr
    assert rh.consume_first_request_headers(child) == {rh.POOL_PIN_SUB_HEADER: "sub-vps-16"}
    assert child._fork_pin_sent is True
