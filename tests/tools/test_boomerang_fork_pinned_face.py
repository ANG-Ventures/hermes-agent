"""t_f53b9671: fork_eligible reads the relay-ORIGIN membership the relay headers use (t_f2d7a918), so a
parent on a pinned face (claude-alx-N, claude-alxf-N) forks on its own seat and model instead of being
refused ``same_lane``. URLs are the Studio's live PROVIDER_REGISTRY values (as in
tests/agent/test_pool_affinity_call_site.py)."""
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
}
_ALX = ("claude-alx-0", "http://127.0.0.1:18818/anthropic")
_ALXF = ("claude-alxf-7", "http://127.0.0.1:18818/face/claude-alrf/anthropic")
_APX = ("claude-apx-3", "http://100.110.132.0:18801/anthropic")
_SEAT = "sub-vps-16"
_MODEL = "claude-fable-5-2"
_NOW = 1_000_000.0 + 60


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _LIVE_URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _parent(provider, url, **kw):
    p = SimpleNamespace(
        provider=provider, base_url=url, _anthropic_base_url=url, api_mode="anthropic_messages",
        model=_MODEL, _delegate_depth=0, side_agent=False, last_served_by=_SEAT, last_served_at=1_000_000.0,
        _cache_ttl="1h", _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        session_id="s", _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _rt(provider, url):
    return {"provider": provider, "base_url": url, "api_mode": "anthropic_messages", "model": _MODEL}


@pytest.mark.parametrize("face", [_ALX, _ALXF])
def test_pinned_face_parent_is_fork_eligible(face):
    assert fork.fork_eligible(_parent(*face), _rt(*face), {}, now=_NOW) == (True, "")


@pytest.mark.parametrize("parent,rt", [
    # (_APX, _APX) forks since t_ffb9bf3e: tests/tools/test_fork_all_claude_lanes.py
    (_ALX, ("claude-alr", _ALX[1])),                # another lane name than the parent's
    (_ALX, (_ALX[0], "https://api.anthropic.com")),  # the child would dial elsewhere
    (("anthropic", "https://api.anthropic.com"), ("anthropic", "https://api.anthropic.com")),
])
def test_non_relay_or_mismatched_lane_is_still_same_lane(parent, rt):
    assert fork.fork_eligible(_parent(*parent), _rt(*rt), {}, now=_NOW) == (False, "same_lane")


@pytest.mark.parametrize("parent,rt", [
    (("claude-alr", _LIVE_URLS["claude-alr"]), ("claude-alr", _LIVE_URLS["claude-apr"])),  # pooled name, two relays
    (_ALX, (_ALX[0], _LIVE_URLS["claude-apr"])),                                        # pinned face, two relays
])
def test_same_provider_on_two_registered_origins_is_same_lane(parent, rt):
    """Both sides on SOME affinity relay is not enough: the child must dial the parent's relay origin."""
    assert fork.fork_eligible(_parent(*parent), _rt(*rt), {}, now=_NOW) == (False, "same_lane")


@pytest.mark.parametrize("provider", ["claude-alr", "claude-apr", _ALX[0]])
@pytest.mark.parametrize("parent_url,rt_url", [
    (None, "http://127.0.0.1:18818/anthropic"),
    ("http://127.0.0.1:18818/anthropic", None),
    (None, None),
    ("not a url", "not a url"),
    ("http://127.0.0.1:notaport/anthropic", "http://127.0.0.1:notaport/anthropic"),
])
def test_missing_or_unparsable_base_url_fails_closed(provider, parent_url, rt_url):
    """Fail closed for every provider, pooled names included: no origin, no fork."""
    parent = _parent(provider, parent_url)
    assert fork.fork_eligible(parent, _rt(provider, rt_url), {}, now=_NOW) == (False, "same_lane")


@pytest.mark.parametrize("face,recorded", [(_ALX, True), (_ALXF, True)])
def test_pinned_face_records_the_seat_that_served_it(face, recorded):
    """seat_known/warm read last_served_*: a pinned relay face records them (a direct seat proxy records its
    box since t_ffb9bf3e: tests/tools/test_fork_all_claude_lanes.py)."""
    agent = _parent(*face, last_served_by=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, face[0], {"x-pool-served-by": _SEAT})
    assert (agent.last_served_by == _SEAT) is recorded
    assert isinstance(agent.last_served_at, float) is recorded


def test_pinned_face_fork_keeps_its_standing_pin():
    """The fork's one-shot pin stays pooled-only: a pinned face child sends its face's own pin."""
    child = SimpleNamespace(provider=_ALX[0], _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: _SEAT})
    assert rh.consume_first_request_headers(child) == {}
    assert child._fork_pin_sent is False
