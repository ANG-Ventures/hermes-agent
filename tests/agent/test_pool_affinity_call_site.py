"""Relay-pool affinity + lane headers on the BUILT request (t_67fc3115, row 7 of
docs/sync/fork-call-site-coverage.md).

``tests/agent/test_pool_affinity_header.py`` and the relay-lane canary call the fork
helper ``_pool_affinity_headers`` directly. A parity merge that drops or re-wires the
call in ``agent/chat_completion_helpers.py::_build_anthropic_kwargs`` keeps both green.
This file drives the real call site (``AIAgent._build_api_kwargs`` on the
``anthropic_messages`` route) and gives each header two tests that go red on exactly its
own regression:

1. ``test_wiring_<header>``: the helper is called at the call site with the LIVE agent
   and a main-turn ``aux_task`` (None), and the header VALUE on the built
   ``extra_headers`` equals what the fork rule derives from that agent.
2. ``test_wire_<header>``: varying only that header's input changes the built header the
   way the fork specifies; with the helper's output dropped at the call site the header
   is absent (the upstream shape).

Plus one pool-scope test: a non-pool provider on the same route carries none of them.
No test here reads source text.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import agent.chat_completion_helpers as cch
from run_agent import AIAgent

_SESSION = "x-hermes-session"
_LANE = "x-hermes-lane"
_LANE_SRC = "x-hermes-lane-src"
_ALL = (_SESSION, _LANE, _LANE_SRC)
_MSGS = [{"role": "user", "content": "hi"}]
_WHERE = "call site = agent/chat_completion_helpers.py::_build_anthropic_kwargs"


@pytest.fixture(autouse=True)
def _no_session_platform_env(monkeypatch):
    # The lane rule falls back to this env var when agent.platform is empty; pin it
    # absent so every derivation below comes from the agent alone.
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)


def _agent(provider="claude-apr", session_id="20261004_120000_aaaaaa", platform="discord",
           delegate_depth=0):
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="k", base_url="http://127.0.0.1:18810/anthropic", provider=provider,
            model="claude-test", api_mode="anthropic_messages", quiet_mode=True,
            skip_context_files=True, skip_memory=True, session_id=session_id,
        )
    agent.api_mode = "anthropic_messages"
    agent.provider = provider
    agent.session_id = session_id
    agent.platform = platform
    agent._delegate_depth = delegate_depth
    return agent


def _headers(agent) -> dict:
    kw = agent._build_api_kwargs(list(_MSGS))
    return dict(kw.get("extra_headers") or {})


def _spy(monkeypatch):
    """Wrap the helper at the binding the call site reads; record (agent, args, kwargs, out)."""
    calls = []
    real = cch._pool_affinity_headers

    def spy(agent, *args, **kwargs):
        out = real(agent, *args, **kwargs)
        calls.append((agent, args, kwargs, dict(out)))
        return out

    monkeypatch.setattr(cch, "_pool_affinity_headers", spy)
    return calls


def _drop_at_call_site(monkeypatch):
    monkeypatch.setattr(cch, "_pool_affinity_headers", lambda agent, *a, **k: {})


def _assert_main_turn_call(calls, agent):
    assert len(calls) == 1, f"{_WHERE}: expected one _pool_affinity_headers call, got {len(calls)}"
    got_agent, args, kwargs, _out = calls[0]
    assert got_agent is agent, f"{_WHERE}: helper must read the LIVE agent"
    aux = args[0] if args else kwargs.get("aux_task")
    assert aux is None, f"{_WHERE}: a main turn passes aux_task=None, got {aux!r}"


# ── x-hermes-session ────────────────────────────────────────────────────────


def test_wiring_x_hermes_session(monkeypatch):
    agent = _agent(session_id="20261004_120000_wiring")
    calls = _spy(monkeypatch)
    h = _headers(agent)
    _assert_main_turn_call(calls, agent)
    # Fork rule: the header carries the live session id verbatim.
    assert h.get(_SESSION) == "20261004_120000_wiring", f"{_WHERE}: {_SESSION} = {h.get(_SESSION)!r}"


def test_wire_x_hermes_session(monkeypatch):
    agent = _agent(session_id="parent_sid")
    assert _headers(agent).get(_SESSION) == "parent_sid"
    agent.session_id = "child_sid_after_compaction"  # only input varied
    assert _headers(agent).get(_SESSION) == "child_sid_after_compaction", (
        f"{_WHERE}: {_SESSION} must follow the live session id per request")
    _drop_at_call_site(monkeypatch)
    assert _SESSION not in _headers(agent), f"{_WHERE}: dropped at call site -> upstream shape"


# ── x-hermes-lane ───────────────────────────────────────────────────────────


def test_wiring_x_hermes_lane(monkeypatch):
    agent = _agent(platform="discord", delegate_depth=0)
    calls = _spy(monkeypatch)
    h = _headers(agent)
    _assert_main_turn_call(calls, agent)
    # Fork rule: top-level main turn on a live messaging platform -> interactive.
    assert h.get(_LANE) == "interactive", f"{_WHERE}: {_LANE} = {h.get(_LANE)!r}"


def test_wire_x_hermes_lane(monkeypatch):
    agent = _agent(platform="discord", delegate_depth=0)
    assert _headers(agent).get(_LANE) == "interactive"
    agent._delegate_depth = 1  # only input varied: a subagent turn
    assert _headers(agent).get(_LANE) == "background", f"{_WHERE}: subagent turn must be background"
    agent._delegate_depth = 0
    agent.platform = "cron"  # only input varied: a scheduled principal
    assert _headers(agent).get(_LANE) == "background", f"{_WHERE}: cron turn must be background"
    agent.platform = "discord"
    _drop_at_call_site(monkeypatch)
    assert _LANE not in _headers(agent), f"{_WHERE}: dropped at call site -> upstream shape"


# ── x-hermes-lane-src ───────────────────────────────────────────────────────


def test_wiring_x_hermes_lane_src(monkeypatch):
    agent = _agent(platform="telegram", delegate_depth=0)
    calls = _spy(monkeypatch)
    h = _headers(agent)
    _assert_main_turn_call(calls, agent)
    # Fork rule: the classifier inputs, main turn -> aux_task "-".
    assert h.get(_LANE_SRC) == "platform=telegram;delegate_depth=0;aux_task=-", (
        f"{_WHERE}: {_LANE_SRC} = {h.get(_LANE_SRC)!r}")


def test_wire_x_hermes_lane_src(monkeypatch):
    agent = _agent(platform="telegram", delegate_depth=0)
    assert _headers(agent).get(_LANE_SRC) == "platform=telegram;delegate_depth=0;aux_task=-"
    agent._delegate_depth = 2  # only input varied
    assert _headers(agent).get(_LANE_SRC) == "platform=telegram;delegate_depth=2;aux_task=-", (
        f"{_WHERE}: {_LANE_SRC} must report the live delegate depth")
    _drop_at_call_site(monkeypatch)
    assert _LANE_SRC not in _headers(agent), f"{_WHERE}: dropped at call site -> upstream shape"


# ── pool scope ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", ["anthropic", "claude-apx-2", "claude-bpx-3"])
def test_wire_non_pool_provider_carries_none(provider):
    h = _headers(_agent(provider=provider))
    leaked = [k for k in _ALL if k in h]
    assert not leaked, f"{_WHERE}: non-pool provider {provider!r} carried {leaked}"


# ── pinned faces of the pooled relays (t_f2d7a918) ───────────────────────────
#
# Membership is the provider's RELAY (base-URL origin), not its name: a pinned face
# (claude-alx-N, claude-alxf-N) dials the same relay origin as claude-alr / claude-alrf
# with ``x-hermes-pin-sub`` and must send the same session + lane headers. A direct
# seat proxy (claude-apx-N, its own box) and any other endpoint get none. URLs below are
# what the Studio's live PROVIDER_REGISTRY resolved on 2026-12-07.

import agent.fork_ext.relay_headers as rh  # noqa: E402

_LIVE_URLS = {
    "claude-apr": "http://127.0.0.1:18810/anthropic",
    "claude-alr": "http://127.0.0.1:18818/anthropic",
    "claude-alrs": "http://127.0.0.1:18818/anthropic",
    "claude-alrf": "http://127.0.0.1:18818/face/claude-alrf/anthropic",
}
_ALX = ("claude-alx-3", "http://127.0.0.1:18818/anthropic")
_ALXF = ("claude-alxf-7", "http://127.0.0.1:18818/face/claude-alrf/anthropic")
_APX = ("claude-apx-3", "http://100.110.132.0:18801/anthropic")


@pytest.fixture
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _LIVE_URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _pinned(provider, base_url, **kw):
    agent = _agent(provider=provider, **kw)
    agent.base_url = base_url
    agent._anthropic_base_url = base_url
    return agent


@pytest.mark.parametrize("provider,url", [_ALX, _ALXF])
def test_pinned_relay_face_carries_session_and_lane(live_relays, provider, url):
    h = _headers(_pinned(provider, url, session_id="20261207_221500_alxsid"))
    assert h.get(_SESSION) == "20261207_221500_alxsid", f"{provider}: {h}"
    assert h.get(_LANE) == "interactive"
    assert h.get(_LANE_SRC) == "platform=discord;delegate_depth=0;aux_task=-"


def test_pinned_relay_face_session_follows_compaction(live_relays):
    agent = _pinned(*_ALX, session_id="parent_sid")
    assert _headers(agent).get(_SESSION) == "parent_sid"
    agent.session_id = "child_sid_after_compaction"
    assert _headers(agent).get(_SESSION) == "child_sid_after_compaction"


def test_pinned_relay_face_lane_src_survives_per_attempt_stamp(live_relays):
    # stamp_correlation_headers runs per HTTP attempt after the build; it must not
    # strip the lane-src the build stamped for a relay face.
    agent = _pinned(*_ALX)
    kw = agent._build_api_kwargs(list(_MSGS))
    cch.stamp_correlation_headers(agent, kw)
    assert kw["extra_headers"].get(_LANE_SRC) == "platform=discord;delegate_depth=0;aux_task=-"
    assert rh.ROUTE_ID_HEADER not in kw["extra_headers"]


@pytest.mark.parametrize("provider,url", [
    _APX,                                                    # direct seat proxy
    ("anthropic", "https://api.anthropic.com"),              # vendor
    ("openrouter", "https://openrouter.ai/api/v1"),          # non-Claude
    ("claude-dslx-3", "http://127.0.0.1:18816/v1"),          # other relay (dlr), not affinity
])
def test_non_affinity_endpoint_carries_none(live_relays, provider, url):
    agent = _pinned(provider, url)
    h = _headers(agent)
    assert not [k for k in _ALL if k in h], f"{provider} @ {url}: {h}"
    kw = {"extra_headers": {_LANE_SRC: "stale"}}
    cch.stamp_correlation_headers(agent, kw)
    if not rh._LANE_SRC_PROVIDER_RE.fullmatch(provider):
        assert _LANE_SRC not in kw["extra_headers"]


@pytest.mark.parametrize("provider", ["claude-apr", "claude-alr"])
def test_pooled_lane_headers_byte_equal(live_relays, provider, monkeypatch):
    agent = _pinned(provider, _LIVE_URLS[provider], session_id="sid_pooled")
    with_registry = _headers(agent)
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: None)
    rh.reset_affinity_relay_origins()
    assert _headers(agent) == with_registry
    assert {k: with_registry[k] for k in _ALL} == {
        _SESSION: "sid_pooled", _LANE: "interactive",
        _LANE_SRC: "platform=discord;delegate_depth=0;aux_task=-"}


def test_fork_seat_pin_never_rides_a_pinned_face(live_relays):
    agent = _pinned(*_ALX)
    agent._first_request_extra_headers = {rh.POOL_PIN_SUB_HEADER: "sub-vps-9"}
    h = _headers(agent)
    assert h.get(rh.POOL_PIN_SUB_HEADER) != "sub-vps-9"
    assert agent._first_request_extra_headers is None   # consumed, not sent


def test_registry_lookup_failure_is_no_headers(monkeypatch):
    def boom(name):
        raise RuntimeError("registry down")
    monkeypatch.setattr(rh, "_provider_base_url", boom)
    rh.reset_affinity_relay_origins()
    try:
        h = _headers(_pinned(*_ALX))
        assert not [k for k in _ALL if k in h]
    finally:
        rh.reset_affinity_relay_origins()


@pytest.mark.parametrize("provider,url", [
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("claude-apx-3", "http://100.110.132.0:18801/v1"),
])
def test_switch_off_relay_to_chat_completions_drops_headers(live_relays, provider, url):
    # Prism f344b5e63a66: a switch/fallback to an OpenAI-wire route replaces base_url
    # and api_mode but leaves the old relay's _anthropic_base_url behind. Membership must
    # follow the ACTIVE transport's destination, never the stale Anthropic field.
    agent = _pinned(*_ALX, session_id="sid_switched")
    assert _headers(agent).get(_SESSION) == "sid_switched"
    agent.provider, agent.api_mode, agent.base_url = provider, "chat_completions", url
    assert agent._anthropic_base_url == _ALX[1]          # stale field still there
    assert rh._pool_affinity_headers(agent) == {}
    kw = cch._merge_pool_affinity_headers(agent, {"extra_headers": {}})
    assert not [k for k in _ALL if k in kw["extra_headers"]], kw
    kw = {"extra_headers": {_LANE_SRC: "stale"}}
    cch.stamp_correlation_headers(agent, kw)
    if not rh._LANE_SRC_PROVIDER_RE.fullmatch(provider):  # apx-N stamps its own (pre-existing)
        assert _LANE_SRC not in kw["extra_headers"]
