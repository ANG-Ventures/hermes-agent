"""t_39f96e9c: forks on the bridge lanes (dlr relay: claude-dtlr, its faces, claude-dtlx-N; bpr tui face:
claude-btpr) through the bridge's per-child key (claude-bpx#609, bridge/src/forkKey.js).

A fork child sends ``user = hermes-sess:<PARENT sid>-fork-<child sid>``: the parent's sid on the wire
(``wire_session_id``) plus the route suffix ``fork-<child sid>``, which the bridge maps back to the parent's
key and seeds the child's own session from. Its cache scope stays its own. The pooled names get the one-shot
first-call seat pin (a dtlx-N face keeps its standing pin), and a 503 refusing that seat ends the fork.
A key the bridge cannot read as a child of the parent is ``bridge_fork_key``: refused, no child.
Driven through the real build path (``_build_child_agent``) and the real kwargs builder.
"""
from __future__ import annotations

import copy
import re
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent.fork_ext.relay_headers as rh
from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from agent.subagents.spawn import _build_child_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_URLS = {
    "claude-dtlr": "http://127.0.0.1:18816/v1",
    "claude-dtlrs": "http://127.0.0.1:18816/v1",
    "claude-dtlrf": "http://127.0.0.1:18816/face/claude-dtlrf/v1",
    "claude-btpr": "http://127.0.0.1:18811/v1",
    "claude-bpr-tui": "http://127.0.0.1:18811/v1",
    "claude-bpr": "http://127.0.0.1:18811/v1",
    "claude-apr": "http://127.0.0.1:18810/anthropic",
}
_LANES = [("claude-dtlr", _URLS["claude-dtlr"]), ("claude-btpr", _URLS["claude-btpr"]),
          ("claude-dtlx-3", _URLS["claude-dtlr"])]
_MODEL = "claude-fable-5-2"
_PARENT_SID = "20261213_214000_a1b2c3"
_TOOLS = [{"type": "function", "function": {"name": n, "description": n,
                                             "parameters": {"type": "object", "properties": {}}}}
          for n in ("read_file", "terminal")]
# claude-bpx 7ca9469 bridge/src/forkKey.js, default childPrefixes ['fork'], applied to the bridge's routingKey.
_BRIDGE_CHILD_RE = re.compile(r"-fork-[A-Za-z0-9_.]{1,64}$")


def _bridge_parent_of(user):
    m = _BRIDGE_CHILD_RE.search(user)
    head = user[: m.start()] if m else None
    return head if head and re.match(r"^hermes-sess:.", head) and not head.endswith(":") else None


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _patches(stack):
    stack.enter_context(patch("tools.schemas.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
    stack.enter_context(patch("tools.schemas.check_toolset_requirements", return_value={}))
    stack.enter_context(patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()))
    stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))


def _parent(provider, url, *, sid=_PARENT_SID, seat="sub-vps-5", idle_s=60.0):
    with ExitStack() as stack:
        _patches(stack)
        parent = AIAgent(api_key="test-key", base_url=url, provider=provider, model=_MODEL,  # gitleaks:allow
                         api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                         session_id=sid)
    parent._cached_system_prompt = "SYS"
    parent._cache_ttl = "1h"
    parent._session_messages = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    rh.note_main_turn_served_by(parent, provider, {"x-pool-served-by": seat} if seat else {})   # the real recorder
    if getattr(parent, "last_served_at", None):
        parent.last_served_at -= idle_s
    return parent


def _build(parent):
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("agent.subagents.config._load_config", return_value={}))
        return _build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                  max_iterations=3, task_count=1, parent_agent=parent, inherit_mode="fork")


def _wire(agent):
    """``(session_id, bridge_route_suffix, cache_scope_id)`` the real builder hands the transport."""
    transport = agent._get_transport()
    seen = {}
    real = transport.build_kwargs

    def _spy(**kw):
        seen.update(kw)
        return real(**kw)

    with patch.object(transport, "build_kwargs", side_effect=_spy):
        agent._build_api_kwargs([{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}])
    return seen["session_id"], seen.get("bridge_route_suffix"), seen.get("cache_scope_id")


@pytest.mark.parametrize("provider,url", _LANES)
def test_fork_child_sends_the_per_child_key_the_bridge_reads_as_the_parents(provider, url):
    parent = _parent(provider, url)
    child = _build(parent)
    other = _build(parent)   # the second child of one parent: its own key, nothing of the first's
    try:
        assert child._inherit_mode == "fork" and child.session_id != _PARENT_SID
        p_sid, p_suffix, p_scope = _wire(parent)
        c_sid, c_suffix, c_scope = _wire(child)
        o_sid, o_suffix, _ = _wire(other)
        assert (p_sid, p_suffix) == (_PARENT_SID, None)                       # the parent's key is unchanged
        assert (c_sid, c_suffix) == (_PARENT_SID, f"fork-{child.session_id}")
        assert (o_sid, o_suffix) == (_PARENT_SID, f"fork-{other.session_id}") and o_suffix != c_suffix
        assert c_scope != p_scope                                               # the cache scope stays the child's
        for suffix in (c_suffix, o_suffix):                                     # the bridge maps it to the parent
            user = f"hermes-sess:{c_sid}-{suffix}"
            assert len(user) <= 96 and _bridge_parent_of(user) == f"hermes-sess:{_PARENT_SID}"
        assert _wire(child)[:2] == (c_sid, c_suffix)                           # later calls keep the same key
    finally:
        for a in (child, other, parent):
            a.close()


@pytest.mark.parametrize("provider,url", _LANES)
def test_lane_fork_child_never_rides_another_provider_with_the_parents_sid(provider, url):
    parent = _parent(provider, url)
    child = _build(parent)
    try:
        child.provider = "openrouter"
        assert rh.wire_session_id(child) == child.session_id
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("psid,csid,api_mode,ok", [
    (_PARENT_SID, "20261213_214001_d4e5f6", "chat_completions", True),
    (_PARENT_SID, "child-with-dash", "chat_completions", False),        # '-' is not in the child-id grammar
    (_PARENT_SID, "c:1", "chat_completions", False),
    (_PARENT_SID, "x" * 65, "chat_completions", False),                # over 64
    ("p" * 50, "c" * 29, "chat_completions", False),                     # prefix+50+6+29 > 96: hashed, no parent
    ("p" * 50, "c" * 28, "chat_completions", True),                      # 96 exactly
    (" " + _PARENT_SID, "c1", "chat_completions", False),               # the plugin strips: another parent key
    (None, "c1", "chat_completions", False),
    (_PARENT_SID, "c1", "anthropic_messages", False),                    # the Messages wire keys on the child's sid
])
def test_bridge_fork_suffix_only_for_a_key_the_bridge_reads(psid, csid, api_mode, ok):
    suffix = fork.bridge_fork_suffix(SimpleNamespace(session_id=psid), SimpleNamespace(session_id=csid, api_mode=api_mode))
    assert suffix == (f"fork-{csid}" if ok else None)
    if ok:
        assert _bridge_parent_of(f"hermes-sess:{psid}-{suffix}") == f"hermes-sess:{psid}"


def test_no_formable_key_is_refused_bridge_fork_key_and_builds_no_child(monkeypatch):
    parent = _parent("claude-dtlr", _URLS["claude-dtlr"])
    monkeypatch.setattr(fork, "bridge_fork_suffix", lambda p, c: None)
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda p: False)
    try:
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "bridge_fork_key"
        assert str(exc.value).endswith(" [lane=claude-dtlr reason=bridge_fork_key]")
    finally:
        parent.close()


def test_bpr_bridge_pool_still_refused_same_lane():
    parent = _parent("claude-bpr", _URLS["claude-bpr"])
    try:
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "same_lane"
    finally:
        parent.close()


def test_lane_parent_without_a_served_seat_is_seat_known():
    parent = _parent("claude-dtlr", _URLS["claude-dtlr"], seat=None)
    try:
        assert getattr(parent, "last_served_by", None) is None
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "seat_known"
    finally:
        parent.close()


# ── the first-call seat pin ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("provider", ["claude-dtlr", "claude-dtlrs", "claude-dtlrf", "claude-btpr", "claude-bpr-tui"])
def test_pooled_lane_names_get_the_one_shot_pin(provider):
    child = SimpleNamespace(provider=provider, _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-5"})
    assert rh.consume_first_request_headers(child) == {rh.POOL_PIN_SUB_HEADER: "sub-vps-5"}
    assert child._fork_pin_sent is True
    rh.note_first_request_served(child)
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is False


def test_pinned_dtlx_face_keeps_its_standing_pin():
    child = SimpleNamespace(provider="claude-dtlx-3", _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-5"})
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is False


def test_built_lane_fork_child_is_armed_with_the_parents_seat():
    parent = _parent("claude-dtlr", _URLS["claude-dtlr"], seat="sub-vps-7")
    child = _build(parent)
    try:
        assert child._fork_pin_armed is True
        assert child._first_request_extra_headers == {rh.POOL_PIN_SUB_HEADER: "sub-vps-7"}
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("provider", ["claude-dtlr", "claude-btpr"])
def test_a_503_refusing_the_pinned_seat_ends_the_fork(provider):
    agent = SimpleNamespace(_inherit_mode="fork", provider=provider, _fork_pin_armed=True, _fork_pin_sent=True)
    error = SimpleNamespace(status_code=503, response=SimpleNamespace(headers={"x-pool-pin-refused": "quota_seat"}))
    with pytest.raises(fork.ForkPinRefused) as exc:
        fork.raise_if_fork_pin_refused(agent, error)
    assert exc.value.reason == "pin_refused:quota_seat"
    assert str(exc.value).endswith(f" [lane={provider} reason=pin_refused]")


def test_lane_relay_serve_records_the_seat_and_time():
    parent = _parent("claude-btpr", _URLS["claude-btpr"], seat=None)
    try:
        rh.note_main_turn_served_by(parent, "claude-btpr", {"x-pool-served-by": "local"})
        assert parent.last_served_by == "local" and time.time() - parent.last_served_at < 5
    finally:
        parent.close()
