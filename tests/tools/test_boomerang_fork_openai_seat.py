"""t_99d7ac4a: a fork from a parent on an OpenAI-seat lane (cpa, openai-codex) is a REAL fork.

These lanes have no relay seat pin. cliproxyapi binds a conversation to one of its accounts by the
session id, and the OpenAI cache bucket is ``prompt_cache_key``; so the child sends the PARENT's session
id and cache scope for its whole run (probe t_80b9ebeb: child first call 24,064 cached of 24,323 on the
parent's account). Every other lane is gated exactly as before. Driven through the real build path
(``_build_child_agent``) and the real kwargs builders (``AIAgent._build_api_kwargs``).
"""
from __future__ import annotations

import copy
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent.fork_ext.relay_headers as rh
from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from agent.subagents.spawn import _build_child_agent
from agent.subagents.toolsets import DELEGATE_BLOCKED_TOOLS
from tests.tools.test_delegate_tool_fork_mode import _build as _claude_build, _warm_parent as _claude_parent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_LANES = {
    "cpa": ("http://127.0.0.1:18812/v1", "chat_completions"),
    "openai-codex": ("https://chatgpt.com/backend-api/codex", "codex_responses"),
    "openai-elr": ("http://127.0.0.1:18829/v1", "codex_responses"),   # t_5dc686ba: the credit relay, same rule
}
_MODEL = "gpt-6.2-sol"
_PARENT_SID = "20261209_100000_parent"
_DENIED = sorted(DELEGATE_BLOCKED_TOOLS)
_TOOLS = [{"type": "function", "function": {"name": n, "description": f"{n} tool",
                                             "parameters": {"type": "object", "properties": {}}}}
          for n in ("read_file", "terminal")]


def _patches(stack):
    stack.enter_context(patch("tools.schemas.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
    stack.enter_context(patch("tools.schemas.check_toolset_requirements", return_value={}))
    stack.enter_context(patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()))
    stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))


def _parent(provider, *, idle_s=60.0, model=_MODEL):
    url, mode = _LANES[provider]
    with ExitStack() as stack:
        _patches(stack)
        parent = AIAgent(api_key="test-key", base_url=url, provider=provider, model=model, api_mode=mode,  # gitleaks:allow
                         quiet_mode=True, skip_context_files=True, skip_memory=True, session_id=_PARENT_SID)
    parent._cached_system_prompt = "SYS"
    parent._session_messages = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    rh.note_main_turn_served_by(parent, provider, None)   # the real recorder: no seat header on these lanes
    parent.last_served_on = (provider, parent.last_served_on[1] - idle_s)
    return parent


def _build(parent, mode="fork"):
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("agent.subagents.config._load_config", return_value={}))
        return _build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                  max_iterations=3, task_count=1, parent_agent=parent, inherit_mode=mode)


def _wire(agent):
    """``(session_id, cache_scope_id, kwargs)`` the real builder hands the transport, plus its output."""
    transport = agent._get_transport()
    seen = {}
    real = transport.build_kwargs

    def _spy(**kw):
        seen.update(kw)
        return real(**kw)

    with patch.object(transport, "build_kwargs", side_effect=_spy):
        out = agent._build_api_kwargs([{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}])
    return seen["session_id"], seen["cache_scope_id"], out


def _rt(provider, url=None, model=_MODEL):
    return {"provider": provider, "base_url": url or _LANES[provider][0], "api_mode": _LANES[provider][1], "model": model}


# ── eligibility ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_openai_seat_parent_is_fork_eligible_without_a_seat(provider):
    parent = _parent(provider)
    assert getattr(parent, "last_served_by", None) is None
    assert fork.fork_eligible(parent, _rt(provider), {}) == (True, "")


@pytest.mark.parametrize("provider", ["cpa", "openai-codex"])
@pytest.mark.parametrize("idle_s,ok", [(50 * 60, True), (56 * 60, False)])
def test_warm_window_is_the_proxy_affinity_ttl(provider, idle_s, ok):
    """1h affinity ttl minus the 5 min margin, whatever the parent's Anthropic cache ttl attrs say."""
    parent = _parent(provider, idle_s=idle_s)
    parent._cache_ttl = "5m"
    assert fork.fork_eligible(parent, _rt(provider), {}) == ((True, "") if ok else (False, "warm"))


@pytest.mark.parametrize("idle_s,ok", [(19 * 60, True), (21 * 60, False), (50 * 60, False)])
def test_openai_elr_warm_window_is_the_measured_cache_bound(idle_s, ok):
    """t_5dc686ba: the elr org's prompt cache read warm at 20 min idle and cold at 40 (probe), not the 1 h binding."""
    parent = _parent("openai-elr", idle_s=idle_s)
    assert fork.fork_eligible(parent, _rt("openai-elr"), {}) == ((True, "") if ok else (False, "warm"))
    assert fork.refusal_line("warm", parent).endswith(" [lane=openai-elr reason=warm]")


@pytest.mark.parametrize("model,idle_s,ok", [
    ("kimi-k3.1-pro", 28 * 60, True), ("kimi-k3.1-pro", 30 * 60, False), ("kimi-k3", 30 * 60, False),
    ("cpa/kimi-k3.1-pro", 30 * 60, False), ("kimi", 30 * 60, False), ("k3", 30 * 60, False),
    ("k3-256k", 30 * 60, False), ("gpt-6.2-sol", 40 * 60, True), ("cpa/gpt-6.3-astra", 40 * 60, True),
])
def test_cpa_kimi_warm_window_is_the_measured_cache_cliff(model, idle_s, ok):
    """t_48e7c7e7: kimi on cpa reads cold past 30 min idle (largest warm fork 29.3 min); gpt on cpa keeps 55."""
    parent = _parent("cpa", idle_s=idle_s, model=model)
    assert parent.model == model   # cpa passes the configured id through verbatim
    assert fork.fork_eligible(parent, _rt("cpa", model=model), {}) == ((True, "") if ok else (False, "warm"))


def test_cpa_kimi_blackbox_bound_is_the_eligibility_bound():
    from plugins.blackbox import fork_floor as ff
    bound = fork.fork_warm_bound_for("cpa", model="kimi-k3.1-pro")
    assert bound == fork.CPA_KIMI_WARM_BOUND_S == 29 * 60
    p = SimpleNamespace(provider="cpa", model="kimi-k3.1-pro",
                        _blackbox_last_call={"ts": 0.0, "provider": "cpa", "model": "kimi-k3.1-pro"})
    assert ff.parent_facts(p, cut=False, now=10.0)["warm_bound_s"] == bound
    assert ff.cold_cause({"ts": 0.0, "provider": "cpa", "model": "kimi-k3.1-pro"}, bound + 1.0, None, None) \
        == "cold_parent_expected"
    assert fork.fork_warm_bound_for("cpa", model="gpt-6.2-sol") == fork.fork_warm_bound_for("cpa") == 55 * 60
    assert fork.fork_warm_bound_for("openai-elr", model="kimi-k3.1-pro") == 20 * 60
    assert fork.fork_warm_bound_for("claude-alr", model="kimi-k3") == fork.fork_warm_bound_for("claude-alr")


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_openai_seat_parent_never_served_is_cold(provider):
    parent = _parent(provider)
    parent.last_served_on = None
    assert fork.fork_eligible(parent, _rt(provider), {}) == (False, "warm")


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_warm_needs_the_last_serve_on_this_provider(provider):
    """F91 low: a parent last served on a Claude lane (fresh last_served_at) and then switched to an
    OpenAI-seat lane with no call served there is cold; a serve on the lane makes it warm again."""
    parent = _parent(provider, idle_s=2 * 3600)
    claude = _claude_parent()
    try:
        claude_headers = {rh._POOL_SERVED_BY_HEADER: "sub-vps-16"}
        parent.base_url, parent.provider = claude.base_url, claude.provider
        rh.note_main_turn_served_by(parent, claude.provider, claude_headers)   # the real Claude-lane recorder
        assert time.time() - parent.last_served_at < 5
        parent.provider, parent.base_url = provider, _LANES[provider][0]
        assert fork.fork_eligible(parent, _rt(provider), {}) == (False, "warm")
        rh.note_main_turn_served_by(parent, provider, None)
        assert fork.fork_eligible(parent, _rt(provider), {}) == (True, "")
    finally:
        claude.close()
        parent.close()


@pytest.mark.parametrize("provider,rt", [
    ("cpa", _rt("openai-codex")),                               # another provider
    ("cpa", _rt("cpa", url="http://127.0.0.1:18899/v1")),        # same name, another origin
    ("openai-codex", _rt("openai-codex", url="https://api.openai.com/v1")),
    ("openai-codex", _rt("cpa")),
])
def test_openai_seat_child_off_the_parent_lane_is_same_lane(provider, rt):
    assert fork.fork_eligible(_parent(provider), rt, {}) == (False, "same_lane")


@pytest.mark.parametrize("provider", ["openai", "openrouter", "xai", "custom"])
def test_any_other_non_relay_lane_is_refused_as_before(provider):
    """MUST HOLD 5: neither a Claude relay lane nor cpa/openai-codex -> same_lane, seat or no seat."""
    url = "https://example.invalid/v1"
    parent = SimpleNamespace(provider=provider, base_url=url, api_mode="chat_completions", model=_MODEL,
                             _delegate_depth=0, side_agent=False, last_served_by="sub-vps-16",
                             last_served_at=time.time() - 60, _cached_system_prompt="SYS", session_id="s",
                             _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])
    assert fork.fork_eligible(parent, {"provider": provider, "base_url": url, "api_mode": "chat_completions",
                                       "model": _MODEL}, {}) == (False, "same_lane")


def test_cold_openai_seat_fork_is_refused_and_builds_no_child():
    parent = _parent("cpa", idle_s=2 * 3600)
    with pytest.raises(fork.ForkRefused) as exc:
        _build(parent)
    assert exc.value.reason == "warm"


# ── the wire: parent's session id and cache scope, for this fork child only ─


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_fork_child_sends_the_parent_session_id_and_cache_scope(provider):
    parent = _parent(provider)
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork" and child.session_id != _PARENT_SID
        p_sid, p_scope, p_out = _wire(parent)
        c_sid, c_scope, c_out = _wire(child)
        assert (c_sid, c_scope) == (p_sid, p_scope) == (_PARENT_SID, p_scope)
        assert c_scope   # a resolved scope, not the child's own
        if provider == "openai-codex":   # on the wire: session_id header + prompt_cache_key
            assert c_out["extra_headers"] == p_out["extra_headers"]
            assert c_out["prompt_cache_key"] == p_out["prompt_cache_key"]
        # later calls keep it: nothing is consumed by the first build
        assert _wire(child)[:2] == (p_sid, p_scope)
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_fresh_child_of_an_openai_seat_parent_sends_its_own_session_id(provider):
    parent = _parent(provider)
    child = _build(parent, mode=None)
    try:
        assert getattr(child, "_fork_wire_session_id", None) is None
        sid, scope, _ = _wire(child)
        assert sid == child.session_id != _PARENT_SID
        assert scope != _wire(parent)[1]
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_another_provider_never_gets_the_parent_id(provider):
    """MUST HOLD 3: the bound id is keyed to the lane, so a fallback activation (which switches
    ``provider``) sends the child's own id. Whether a fork's first call may fall back at all is
    t_855481e7's one code path for every fork child (MUST HOLD 4), not a second rule here."""
    parent = _parent(provider)
    child = _build(parent)
    try:
        p_sid, p_scope, _ = _wire(parent)
        assert _wire(child)[:2] == (_PARENT_SID, p_scope)     # on the fork provider: the parent's
        child.provider = "openrouter"
        c_sid, c_scope, _ = _wire(child)                       # F91 property 3: nothing of the parent's
        assert c_sid == rh.wire_session_id(child) == child.session_id != _PARENT_SID
        assert c_scope and c_scope != p_scope and rh.wire_cache_scope(child) is None
        child.provider = provider
        assert rh.wire_session_id(child) == _PARENT_SID and rh.wire_cache_scope(child) == p_scope
    finally:
        child.close()
        parent.close()


def test_revert_fork_overlay_drops_the_binding():
    parent = _parent("cpa")
    child = _build(parent)
    try:
        undo = {"_fork_wire_session_id": None}
        fork.revert_fork_overlay(child, undo)
        assert rh.wire_session_id(child) == child.session_id and rh.wire_cache_scope(child) is None
    finally:
        child.close()
        parent.close()


# ── permissions: the same rule as a Claude fork (hermes-agent#801, #812) ──


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_openai_seat_fork_keeps_parent_schemas_but_leaf_permissions(provider):
    parent = _parent(provider)
    parent.tools = list(parent.tools) + [{"type": "function", "function": {
        "name": n, "description": n, "parameters": {"type": "object", "properties": {}}}} for n in _DENIED]
    parent.valid_tool_names = set(parent.valid_tool_names) | set(_DENIED)
    child = _build(parent)
    claude_parent = _claude_parent()
    claude_parent.tools = copy.deepcopy(parent.tools)
    claude_parent.valid_tool_names = set(parent.valid_tool_names)
    claude_child = _claude_build(claude_parent)
    try:
        assert [t["function"]["name"] for t in child.tools] == [t["function"]["name"] for t in parent.tools]
        assert not set(_DENIED) & set(child.valid_tool_names)
        assert child._fork_denied_tool_names == frozenset(_DENIED)
        for name in _DENIED:
            assert child._repair_tool_call(name) is None
        # nothing a Claude fork child of the same session could not call
        assert set(child.valid_tool_names) <= set(claude_child.valid_tool_names)
    finally:
        for a in (child, parent, claude_child, claude_parent):
            a.close()


# ── Claude lanes unchanged ─────────────────────────────────────────────────


def test_claude_fork_child_is_not_bound_to_the_parent_session_id():
    parent = _claude_parent()
    child = _claude_build(parent)
    try:
        assert child._inherit_mode == "fork"
        assert getattr(child, "_fork_wire_session_id", None) is None
        assert rh.wire_session_id(child) == child.session_id
        assert child._fallback_chain == parent._fallback_chain
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("provider", sorted(_LANES))
def test_openai_seat_serve_does_not_warm_a_claude_seat(provider):
    """Prism c936227da938: a serve on an OpenAI-seat lane writes nothing a Claude lane's fork decision
    reads. A Claude parent with an old serve time, served on cpa/openai-codex and back on its Claude lane
    before any Claude serve, is refused warm, as on main."""
    parent = _claude_parent()
    try:
        claude_provider, claude_url = parent.provider, parent.base_url
        rt = {"provider": claude_provider, "base_url": claude_url, "api_mode": parent.api_mode, "model": parent.model}
        parent.last_served_at = time.time() - 2 * 3600
        assert fork.fork_eligible(parent, rt, {}) == (False, "warm")
        parent.provider, parent.base_url = provider, _LANES[provider][0]
        rh.note_main_turn_served_by(parent, provider, None)
        assert parent.last_served_on[0] == provider
        parent.provider, parent.base_url = claude_provider, claude_url
        assert fork.fork_eligible(parent, rt, {}) == (False, "warm")
    finally:
        parent.close()


def test_claude_lane_still_needs_a_known_seat_and_records_none_without_one():
    parent = _claude_parent()
    parent.last_served_by = None
    rt = {"provider": parent.provider, "base_url": parent.base_url, "api_mode": parent.api_mode, "model": parent.model}
    assert fork.fork_eligible(parent, rt, {}) == (False, "seat_known")
    before = parent.last_served_at
    rh.note_main_turn_served_by(parent, parent.provider, None)
    assert parent.last_served_at == before
