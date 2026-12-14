"""t_5dc686ba (owner 2026-12-09: a requested fork is a real fork or one refusal line, on every lane).

- claude-btpx-N dials box N's claude-bpx bridge direct (tui, chat_completions): ONE seat, the box, so the seat is
  the lane name (as claude-apx-N), and the child sends the bridge's per-child key
  ``hermes-sess:<parent>-fork-<child>`` (claude-bpx#609) as on the dtlr relay. No key: bridge_fork_key, no child.
- claude-alx-N is the claude-apx-N rule ONLY while its registry origin is claude-apx-N's (today alx-26, whose seat
  is pool-disabled and dialled direct); every other alx-N keeps the relay affinity path and x-pool-served-by.
- claude-bpx-N (the sdk face, same bridge URL) stays same_lane.
Driven through the real build path (``_build_child_agent``) and the real kwargs builder.
"""
from __future__ import annotations

import pytest

import agent.fork_ext.relay_headers as rh
from tests.tools.test_fork_bridge_lanes import _bridge_parent_of, _build, _parent, _wire
from tools import delegate_tool_fork as fork

_URLS = {
    "claude-btpx-26": "http://100.96.183.86:3556/v1",
    "claude-bpx-26": "http://100.96.183.86:3556/v1",
    "claude-btpx-0": "http://100.64.0.9:3556/v1",
    "claude-apx-26": "http://100.96.183.86:18801/anthropic",
    "claude-alx-26": "http://100.96.183.86:18801/anthropic",
    "claude-apx-5": "http://100.110.1.5:18801/anthropic",
    "claude-alx-5": "http://127.0.0.1:18818/anthropic",
    "claude-alr": "http://127.0.0.1:18818/anthropic",
    "claude-dtlr": "http://127.0.0.1:18816/v1",
    "claude-btpr": "http://127.0.0.1:18811/v1",
}
_BTPX = ("claude-btpx-26", _URLS["claude-btpx-26"])
_NOW = 1_000_000.0 + 60


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _rt(provider, url, api_mode):
    return {"provider": provider, "base_url": url, "api_mode": api_mode, "model": "claude-fable-5-2"}


# ── claude-btpx-N ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("provider,seat", [("claude-btpx-26", "sub-vps-26"), ("claude-btpx-0", "local")])
def test_btpx_parent_records_the_box_as_its_seat_and_is_eligible(provider, seat):
    parent = _parent(provider, _URLS[provider], seat=None)   # the bridge sends no x-pool-served-by
    try:
        assert rh.fork_seat_lane(provider) == "btpx" and parent.last_served_by == seat
        assert fork.fork_eligible(parent, _rt(provider, _URLS[provider], "chat_completions"), {}) == (True, "")
    finally:
        parent.close()


def test_btpx_children_send_the_per_child_key_the_bridge_reads_as_the_parents():
    parent = _parent(*_BTPX, seat=None)
    child, other = _build(parent), _build(parent)   # two overlapping children of one parent
    try:
        c_sid, c_suffix, c_scope = _wire(child)
        o_sid, o_suffix, _ = _wire(other)
        assert _wire(parent)[:2] == (parent.session_id, None)
        assert (c_sid, c_suffix) == (parent.session_id, f"fork-{child.session_id}")
        assert (o_sid, o_suffix) == (parent.session_id, f"fork-{other.session_id}") and o_suffix != c_suffix
        assert c_scope != _wire(parent)[2]
        for suffix in (c_suffix, o_suffix):
            assert _bridge_parent_of(f"hermes-sess:{c_sid}-{suffix}") == f"hermes-sess:{parent.session_id}"
        assert rh.consume_first_request_headers(child) == {}   # no pin header: the box is the only seat
    finally:
        for a in (child, other, parent):
            a.close()


def test_btpx_without_a_formable_key_is_refused_bridge_fork_key_and_builds_no_child(monkeypatch):
    parent = _parent(*_BTPX, sid="p" * 80, seat=None)   # no child id fits the bridge's 96-char key
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda p: False)
    try:
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "bridge_fork_key"
        assert str(exc.value).endswith(" [lane=claude-btpx-26 reason=bridge_fork_key]")
    finally:
        parent.close()


def test_bpx_sdk_face_on_the_same_bridge_stays_same_lane():
    parent = _parent("claude-bpx-26", _URLS["claude-bpx-26"], seat=None)
    try:
        assert rh.fork_seat_lane("claude-bpx-26") == "" and getattr(parent, "last_served_by", None) is None
        assert fork.fork_eligible(parent, _rt("claude-bpx-26", _URLS["claude-bpx-26"], "chat_completions"), {}) \
            == (False, "same_lane")
    finally:
        parent.close()


@pytest.mark.parametrize("name", ["claude-btpx-00", "claude-btpx-", "claude-btpxf-3", "claude-bpx-3"])
def test_only_the_btpx_n_grammar_is_the_btpx_lane(name):
    assert rh.fork_seat_lane(name) == ""


# ── claude-alx-N ────────────────────────────────────────────────────────────────────────

def _alx(provider, url, seat=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        provider=provider, base_url=url, _anthropic_base_url=url, api_mode="anthropic_messages",
        model="claude-fable-5-2", _delegate_depth=0, side_agent=False, last_served_by=seat, last_served_at=None,
        _cache_ttl="1h", _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        session_id="sid-parent", _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])


def test_alx_on_its_apx_seats_own_origin_is_the_apx_rule():
    a = _alx("claude-alx-26", _URLS["claude-alx-26"])
    assert rh.fork_seat_lane("claude-alx-26") == "apx"
    rh.note_main_turn_served_by(a, "claude-alx-26", {"x-pool-served-by": "sub-vps-9"})   # a stray header cannot move it
    assert a.last_served_by == "sub-vps-26"
    a.last_served_at = 1_000_000.0
    assert fork.fork_eligible(a, _rt("claude-alx-26", _URLS["claude-alx-26"], "anthropic_messages"), {}, now=_NOW) \
        == (True, "")
    child = _alx("claude-alx-26", _URLS["claude-alx-26"])
    child._first_request_extra_headers = {rh.POOL_PIN_SUB_HEADER: "sub-vps-26"}
    assert rh.consume_first_request_headers(child) == {}   # never a pin header off the relay


def test_alx_on_the_relay_keeps_the_affinity_path_and_served_by():
    a = _alx("claude-alx-5", _URLS["claude-alx-5"])
    assert rh.fork_seat_lane("claude-alx-5") == ""
    rh.note_main_turn_served_by(a, "claude-alx-5", {"x-pool-served-by": "sub-vps-12"})
    assert a.last_served_by == "sub-vps-12"


def test_alx_off_both_the_relay_and_its_apx_origin_is_same_lane(monkeypatch):
    monkeypatch.setitem(_URLS, "claude-alx-26", "http://100.64.7.7:18801/anthropic")
    rh.reset_affinity_relay_origins()
    a = _alx("claude-alx-26", _URLS["claude-alx-26"], seat="sub-vps-26")
    a.last_served_at = 1_000_000.0
    assert rh.fork_seat_lane("claude-alx-26") == ""
    assert fork.fork_eligible(a, _rt("claude-alx-26", _URLS["claude-alx-26"], "anthropic_messages"), {}, now=_NOW) \
        == (False, "same_lane")
