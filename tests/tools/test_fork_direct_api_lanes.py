"""t_c503c92a: forks on DIRECT API key lanes (refuseless, redpill, chutes, spark-glm53, xai-oauth, anthropic key ...).

A direct lane has no seat: one key, one endpoint, one model is one lane by construction. A fork is eligible when the
child resolves the parent's lane name, endpoint, wire, credential and model. Owner rule: a lane with a prompt cache
(refuseless and redpill measured: 2048 / 3648 cached tokens on a repeated prompt) is never forked cold, so the parent
must have been served on it, on the same model, inside its measured bound (DIRECT_API_WARM_BOUND_S when unmeasured).
Only a lane MEASURED with no cache (a None row) forks at any idle, and its fork line says "no cache on this lane".
Relay lanes keep their own rules.
Driven through the real recorders, the real build path (``_build_child_agent``) and the real kwargs builder.
"""
from __future__ import annotations

import copy
import logging
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent.fork_ext.relay_headers as rh
from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from agent.subagents.spawn import _build_child_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

_KEY = "test-direct-key"   # gitleaks:allow
_PARENT_SID = "20261221_080000_parent"
# provider class -> (lane name, base_url, api_mode, model)
_CLASSES = {
    "openai_wire_cached": ("refuseless", "https://api.refuseless.com/v1", "chat_completions", "kimi-k3.1-pro-abliterated"),
    "openai_wire_tee": ("redpill", "https://tee.redpill.ai/v1", "chat_completions", "phala/glm-5.3-uncensored"),
    "lan_vllm": ("spark-glm53", "http://10.37.10.237:8010/v1", "chat_completions", "glm-5.3-nvfp4"),
    "anthropic_key": ("anthropic", "https://api.anthropic.com", "anthropic_messages", "claude-opus-5-5"),
}
_TOOLS = [{"type": "function", "function": {"name": n, "description": f"{n} tool",
                                             "parameters": {"type": "object", "properties": {}}}}
          for n in ("read_file", "terminal")]


def _patches(stack):
    stack.enter_context(patch("tools.schemas.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
    stack.enter_context(patch("tools.schemas.check_toolset_requirements", return_value={}))
    stack.enter_context(patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()))
    stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))


def _usage(cached):
    return SimpleNamespace(prompt_tokens=4000, completion_tokens=5, total_tokens=4005,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=cached))


def _serve(agent, provider, cached):
    """One served main-turn call, through the two real recorders in the order chat_completion_helpers calls them."""
    rh.note_main_turn_served_by(agent, provider, None)
    rh.note_main_turn_cache_split(agent, _usage(cached))


def _parent(cls, *, reads=(0, 2048), idle_s=10.0):
    lane, url, mode, model = _CLASSES[cls]
    with ExitStack() as stack:
        _patches(stack)
        parent = AIAgent(api_key=_KEY, base_url=url, provider=lane, model=model, api_mode=mode,
                         quiet_mode=True, skip_context_files=True, skip_memory=True, session_id=_PARENT_SID)
    parent._cached_system_prompt = "SYS"
    parent._session_messages = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    for cached in reads:
        _serve(parent, lane, cached)
    if reads:
        on = parent.last_served_on
        parent.last_served_on = (on[0], on[1] - idle_s, *on[2:])
    return parent


def _rt(cls, **kw):
    lane, url, mode, model = _CLASSES[cls]
    return {"provider": lane, "base_url": url, "api_mode": mode, "model": model, "api_key": _KEY, **kw}


def _build(parent, mode="fork"):
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("agent.subagents.config._load_config", return_value={}))
        return _build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                  max_iterations=3, task_count=1, parent_agent=parent, inherit_mode=mode)


def _wire(agent):
    transport = agent._get_transport()
    seen = {}
    real = transport.build_kwargs

    def _spy(**kw):
        seen.update(kw)
        return real(**kw)

    with patch.object(transport, "build_kwargs", side_effect=_spy):
        agent._build_api_kwargs([{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}])
    return seen.get("session_id"), seen.get("cache_scope_id")


# ── which lanes are direct ──────────────────────────────────────────────────


@pytest.mark.parametrize("cls", sorted(_CLASSES))
def test_direct_lane_parent_forks_with_no_seat(cls):
    parent = _parent(cls)
    assert rh.direct_api_lane(parent) == _CLASSES[cls][0]
    assert getattr(parent, "last_served_by", None) is None
    assert fork.fork_eligible(parent, _rt(cls), {}) == (True, "")


@pytest.mark.parametrize("provider,url", [
    ("openrouter", "https://openrouter.ai/api/v1"),          # aggregator: upstream pick not bound to the parent's
    ("someproxy", "https://openrouter.ai/api/v1"),           # aggregator by host
    ("local-relay", "http://127.0.0.1:18899/v1"),             # loopback: a local relay we cannot see behind
    ("local-relay", "http://localhost:18899/v1"),
    ("claude-dtlx-3", "http://10.37.10.5:18816/v1"),          # claude lanes keep their own rules (t_06902809)
    ("cpa", "https://example.invalid/v1"),                    # OpenAI-seat lane: its own rule
])
def test_not_a_direct_lane(provider, url):
    agent = SimpleNamespace(provider=provider, base_url=url, api_mode="chat_completions")
    assert rh.direct_api_lane(agent) == ""


def test_bare_custom_runtime_is_named_by_its_requested_provider():
    agent = SimpleNamespace(provider="custom", requested_provider="Refuseless", base_url=_CLASSES["openai_wire_cached"][1],
                            api_mode="chat_completions")
    assert rh.direct_api_lane(agent) == "refuseless"


# ── same lane: endpoint, credential, model ──────────────────────────────────


@pytest.mark.parametrize("change", [
    {"api_key": "another-key"},                                   # another account on the same endpoint
    {"api_key": None},                                            # no key to compare
    {"api_key": lambda: _KEY},                                    # a minted token cannot be compared
    {"base_url": "https://api.refuseless.com/v2"},                # another path on the same host
    {"base_url": "https://eu.refuseless.com/v1"},                 # another host
    {"provider": "redpill"},                                      # another lane
    {"api_mode": "codex_responses"},                              # another wire
])
def test_child_off_the_parent_direct_lane_is_same_lane(change):
    parent = _parent("openai_wire_cached")
    assert fork.fork_eligible(parent, _rt("openai_wire_cached", **change), {}) == (False, "same_lane")


def test_trailing_slash_is_the_same_endpoint():
    parent = _parent("openai_wire_cached")
    rt = _rt("openai_wire_cached", base_url=_CLASSES["openai_wire_cached"][1] + "/")
    assert fork.fork_eligible(parent, rt, {}) == (True, "")


def test_parent_with_no_plain_key_is_same_lane():
    parent = _parent("openai_wire_cached")
    parent.api_key = ""   # a lane whose key the parent does not hold as a plain string
    assert fork.fork_eligible(parent, _rt("openai_wire_cached", api_key=""), {}) == (False, "same_lane")


def test_a_direct_fork_cannot_change_model():
    parent = _parent("openai_wire_cached")
    assert fork.fork_eligible(parent, _rt("openai_wire_cached", model="kimi-k3"), {}) == (False, "same_model")


# ── warm: a caching lane is never forked cold ───────────────────────────────


@pytest.mark.parametrize("reads", [(0, 2048), (0,)])   # cache seen, or not known yet: both bounded
@pytest.mark.parametrize("cls,idle_s,ok", [
    ("openai_wire_cached", 14 * 60, True),    # refuseless: measured warm at 5, 10 and 20 min idle
    ("openai_wire_cached", 15 * 60 + 1, False),
    ("lan_vllm", 20, True),                    # no measured row: the 30 s default
    ("lan_vllm", 31, False),
    ("anthropic_key", 3600, False),
])
def test_caching_or_unmeasured_direct_lane_needs_a_warm_parent(reads, cls, idle_s, ok):
    parent = _parent(cls, reads=reads, idle_s=idle_s)
    assert fork.fork_eligible(parent, _rt(cls), {}) == ((True, "") if ok else (False, "warm"))


def test_bounds_are_the_measured_rows():
    assert rh.DIRECT_LANE_WARM_BOUND_S == {"refuseless": 900, "redpill": 30}
    assert rh.DIRECT_API_WARM_BOUND_S == 30


@pytest.mark.parametrize("reads", [(0, 3648), (0, 0, 0)])   # zero-read follow-ups do not outrank the measured row
@pytest.mark.parametrize("idle_s,ok", [(20, True), (31, False), (6 * 3600, False)])
def test_redpill_is_a_caching_lane_with_its_keyed_30s_bound(reads, idle_s, ok):
    """redpill with the fork's cache key: warm at 5/15/30 s, cold at 60 s. Outside 30 s the fork is refused, not
    run cold under a "no cache" label (owner rule)."""
    parent = _parent("openai_wire_tee", reads=reads, idle_s=idle_s)
    assert rh.direct_lane_cache_class(parent, "redpill") == "cached"
    assert fork.fork_eligible(parent, _rt("openai_wire_tee"), {}) == ((True, "") if ok else (False, "warm"))


def test_zero_read_followups_do_not_class_a_lane_no_cache():
    """Outside read on #1177: zero reads can be prompts under the minimum cacheable size on a caching lane. An
    unmeasured lane keeps the 30 s bound, so six hours idle is refused."""
    parent = _parent("lan_vllm", reads=(0, 0, 0), idle_s=6 * 3600)
    assert rh.direct_lane_cache_class(parent, "spark-glm53") == "unknown"
    assert fork.fork_eligible(parent, _rt("lan_vllm"), {}) == (False, "warm")


def test_model_switch_inside_the_provider_is_cold():
    """The warm stamp is (provider, time, model): the old model's warmth is not the new model's cache."""
    parent = _parent("openai_wire_cached", idle_s=10.0)
    assert parent.last_served_on[2] == "kimi-k3.1-pro-abliterated"
    parent.model = "kimi-k3"
    assert fork.fork_eligible(parent, _rt("openai_wire_cached", model="kimi-k3"), {}) == (False, "warm")


def test_parent_never_served_on_the_lane_is_cold():
    parent = _parent("openai_wire_cached", reads=())
    assert fork.fork_eligible(parent, _rt("openai_wire_cached"), {}) == (False, "warm")


# ── the built child: parent's bytes AND the parent's cache scope ────────────


@pytest.mark.parametrize("cls", ["openai_wire_cached", "openai_wire_tee", "lan_vllm"])
def test_direct_fork_child_is_built_and_carries_the_parent_cache_scope(cls):
    parent = _parent(cls)
    parent_sid, parent_scope = _wire(parent)
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork"
        assert child.provider == parent.provider and child.base_url == parent.base_url
        assert fork.request_fingerprint(child) == fork.request_fingerprint(parent)
        assert _wire(child) == (parent_sid, parent_scope)
        assert child._fork_lane_cache != "none"
    finally:
        child.close()
        parent.close()


def test_no_cache_lane_fork_line_says_so(caplog):
    """Only a measured None row classes a lane "none" (none today): it forks at any idle and the line says so."""
    with patch.dict(rh.DIRECT_LANE_WARM_BOUND_S, {"spark-glm53": None}):
        parent = _parent("lan_vllm", idle_s=6 * 3600)
        assert fork.fork_eligible(parent, _rt("lan_vllm"), {}) == (True, "")
        child = _build(parent)
    try:
        assert child._fork_lane_cache == "none"
        caplog.set_level(logging.INFO, logger="agent.subagents.spawn")
        rh.note_fork_first_response(child, None, _usage(0))
        assert 'lane_cache=none ("no cache on this lane")' in caplog.text
    finally:
        child.close()
        parent.close()


def test_cold_direct_fork_is_refused_and_builds_no_child():
    parent = _parent("openai_wire_cached", idle_s=3600)
    with pytest.raises(fork.ForkRefused) as exc:
        _build(parent)
    assert exc.value.reason == "warm"
    assert str(exc.value).endswith(" [lane=refuseless reason=warm]")


# ── Prism round 1 on #1177 ──────────────────────────────────────────────────


def test_measured_cached_lane_ignores_zero_read_followups():
    """d706d33afd13: refuseless has a measured 15 min row; quick zero-read follow-ups must not turn it into "none"
    (that admitted a fork an hour cold)."""
    parent = _parent("openai_wire_cached", reads=(0, 0, 0), idle_s=3600)
    assert rh.direct_lane_cache_class(parent, "refuseless") == "cached"
    assert fork.fork_eligible(parent, _rt("openai_wire_cached"), {}) == (False, "warm")


@pytest.mark.parametrize("requested,bound,cls", [
    ("custom:refuseless", 15 * 60, "cached"), ("custom:redpill", 30, "cached"),
])
def test_custom_colon_spelling_keeps_the_measured_row(requested, bound, cls):
    """04635a7795b4: runtime_provider keeps ``custom:<name>``; the lane is ``<name>`` and its measured row applies."""
    agent = SimpleNamespace(provider="custom", requested_provider=requested, base_url="https://api.example.com/v1",
                            api_mode="chat_completions", acp_command=None)
    assert rh._lane_name(agent) == requested.split(":", 1)[1]
    assert rh.direct_warm_bound_s(agent) == bound
    assert rh.direct_lane_cache_class(agent, "custom") == cls


def test_custom_colon_refuseless_parent_forks_after_a_minute_idle():
    parent = _parent("openai_wire_cached", reads=())
    parent.provider, parent.requested_provider = "custom", "custom:refuseless"
    for cached in (0, 2048):
        _serve(parent, "custom", cached)
    on = parent.last_served_on
    parent.last_served_on = (on[0], on[1] - 60.0, on[2])
    assert rh.direct_api_lane(parent) == "refuseless"
    assert fork.fork_eligible(parent, _rt("openai_wire_cached", provider="custom",
                                          requested_provider="custom:refuseless"), {}) == (True, "")


def test_direct_fork_child_gets_no_credential_pool():
    """71c843a7599e: the child keeps the key fork_eligible compared; no pool lease may swap in another account's."""
    parent = _parent("openai_wire_cached")
    pool = MagicMock(name="refuseless_pool")
    with patch("agent.subagents.spawn._resolve_child_credential_pool", return_value=pool):
        child = _build(parent)
        plain = _build(parent, mode=None)
    try:
        assert child._fork_credential_pinned is True
        assert child._credential_pool is None and child.api_key == _KEY
        assert plain._credential_pool is pool   # a non-fork child still shares the pool
    finally:
        child.close()
        plain.close()
        parent.close()


def test_direct_fork_child_ignores_the_turn_start_env_key_refresh():
    """aeee324802be: the turn-start .env refresh must not swap the key fork_eligible compared (no pool, no baseline)."""
    parent = _parent("openai_wire_cached")
    url = _CLASSES["openai_wire_cached"][1]
    with patch("agent.subagents.spawn._resolve_child_credential_pool", return_value=None):
        child = _build(parent)
        plain = _build(parent, mode=None)
    try:
        for agent in (child, plain):
            agent._resolve_env_credentials = lambda: ("other-env-key", url, url)   # gitleaks:allow
            agent._replace_primary_openai_client = lambda **kw: True
        assert child._try_refresh_env_client_credentials() is False
        assert child.api_key == _KEY
        assert plain._try_refresh_env_client_credentials() is True   # the refresh is live for a non-fork child
        assert plain.api_key == "other-env-key"
    finally:
        child.close()
        plain.close()
        parent.close()



def test_direct_anthropic_fork_child_ignores_the_anthropic_token_refresh():
    """e377954e8ca0: a pinned child on a direct ``anthropic`` lane keeps the compared key on a Messages call."""
    parent = _parent("anthropic_key")
    with patch("agent.subagents.spawn._resolve_child_credential_pool", return_value=None):
        child = _build(parent)
        plain = _build(parent, mode=None)
    try:
        assert child._fork_credential_pinned is True
        with patch("agent.anthropic_credentials.resolve_anthropic_token", return_value="sk-ant-other"), \
                patch.object(type(child), "_build_direct_anthropic_client", lambda self, t, u: MagicMock()):
            assert child._try_refresh_anthropic_client_credentials() is False
            assert child._anthropic_api_key == _KEY
            assert plain._try_refresh_anthropic_client_credentials() is True   # live for a non-fork child
            assert plain._anthropic_api_key == "sk-ant-other"
    finally:
        child.close()
        plain.close()
        parent.close()


@pytest.mark.parametrize("method", [
    "_try_refresh_codex_client_credentials", "_try_refresh_nous_client_credentials",
    "_try_refresh_vertex_client_credentials", "_try_refresh_anthropic_client_credentials",
])
def test_every_credential_refresh_returns_early_for_a_pinned_child(method):
    """Every post-construction key/base_url refresh in client_lifecycle stops on the pin, before any resolver runs."""
    agent = SimpleNamespace(_fork_credential_pinned=True, provider={
        "_try_refresh_codex_client_credentials": "openai-codex",
        "_try_refresh_nous_client_credentials": "nous",
        "_try_refresh_vertex_client_credentials": "vertex",
        "_try_refresh_anthropic_client_credentials": "anthropic",
    }[method], api_mode={
        "_try_refresh_codex_client_credentials": "codex_responses",
        "_try_refresh_anthropic_client_credentials": "anthropic_messages",
    }.get(method, "chat_completions"), api_key=_KEY, base_url="https://x.example/v1",
        _anthropic_api_key=_KEY, _anthropic_base_url="https://api.anthropic.com", model="m")
    fn = getattr(AIAgent, method).__wrapped__
    resolvers = {
        "_try_refresh_codex_client_credentials": "hermes_cli.auth.resolve_codex_runtime_credentials",
        "_try_refresh_nous_client_credentials": "hermes_cli.auth.resolve_nous_runtime_credentials",
        "_try_refresh_vertex_client_credentials": "agent.vertex_adapter.get_vertex_config",
        "_try_refresh_anthropic_client_credentials": "agent.anthropic_credentials.resolve_anthropic_token",
    }
    with patch(resolvers[method]) as resolver:   # the methods swallow resolver errors: assert it never ran
        assert fn(agent) is False
    assert resolver.call_count == 0


def test_copilot_token_apply_refuses_a_pinned_child():
    agent = SimpleNamespace(_fork_credential_pinned=True, api_key=_KEY, base_url="https://x.example/v1")
    assert AIAgent._apply_copilot_token(agent, "other", "https://other.example", reason="t") is False
    assert agent.api_key == _KEY and agent.base_url == "https://x.example/v1"



def test_pool_swap_refuses_a_pinned_child_and_still_swaps_a_plain_one():
    """Pool rotation and the post-fallback primary restore both install keys through _swap_credential."""
    parent = _parent("openai_wire_cached")
    with patch("agent.subagents.spawn._resolve_child_credential_pool", return_value=None):
        child = _build(parent)
        plain = _build(parent, mode=None)
    entry = SimpleNamespace(id="other", runtime_api_key="other-pool-key", runtime_base_url=_CLASSES["openai_wire_cached"][1])
    try:
        for agent in (child, plain):
            agent._replace_primary_openai_client = lambda **kw: True
        assert child._swap_credential(entry) is False
        assert child.api_key == _KEY
        from run_agent import SwapOutcome
        assert plain._swap_credential(entry) == SwapOutcome.SWAPPED   # rotation is live for a non-fork child
        assert plain.api_key == "other-pool-key"
    finally:
        child.close()
        plain.close()
        parent.close()


# ── outside read 1177c (Apollo 12:20 12-21): four refusals ───────────────────


def test_served_direct_fork_child_skips_fallback_on_its_pinned_provider():
    """A same-provider fallback (another key) is skipped before any mutation; another provider is still tried."""
    from agent.chat_completion_helpers import try_activate_fallback

    parent = _parent("openai_wire_cached")
    chain = [{"provider": "refuseless", "model": "other-model", "api_key": "key-B"},
             {"provider": "custom:refuseless", "model": "other-model", "api_key": "key-B"},
             {"provider": "redpill", "model": "phala/glm-5.3-uncensored", "api_key": "key-C"}]
    with patch("agent.subagents.spawn._resolve_child_credential_pool", return_value=None):
        child = _build(parent)
        plain = _build(parent, mode=None)
    try:
        for agent in (child, plain):
            agent._fallback_chain, agent._fallback_index = copy.deepcopy(chain), 0
        child._fork_first_served = True   # served: the unserved-fork refusal does not apply
        with patch("agent.auxiliary_client.resolve_provider_client", return_value=(None, None)) as resolver:
            assert try_activate_fallback(child) is False
            assert [c.args[0] for c in resolver.call_args_list] == ["redpill"]
            assert child.api_key == _KEY and child.provider == "refuseless"
            resolver.reset_mock()
            try_activate_fallback(plain)   # a non-fork child still tries its same-provider entries
            assert [c.args[0] for c in resolver.call_args_list][:2] == ["refuseless", "custom:refuseless"]
    finally:
        child.close()
        plain.close()
        parent.close()


def test_native_anthropic_parent_that_refreshed_its_key_is_refused_credential():
    """Messages requests send _anthropic_api_key; after a parent refresh it is not the api_key the child is built on."""
    parent = _parent("anthropic_key")
    try:
        assert fork.fork_eligible(parent, _rt("anthropic_key"), {}) == (True, "")
        with patch("agent.anthropic_credentials.resolve_anthropic_token", return_value="sk-ant-other"), \
                patch.object(type(parent), "_build_direct_anthropic_client", lambda self, t, u: MagicMock()):
            assert parent._try_refresh_anthropic_client_credentials() is True
        # v0.21.6 moves every holder of the old token, api_key included. A holder left behind is still refused.
        assert parent._anthropic_api_key == parent.api_key == "sk-ant-other"
        parent.api_key = _KEY
        assert fork.fork_eligible(parent, _rt("anthropic_key"), {}) == (False, "credential")
        assert "credential" in fork.REFUSAL_REASONS
    finally:
        parent.close()


def test_parent_with_a_default_query_is_refused():
    """A base_url query moves into default_query (agent_init); the child neither carries nor compares it."""
    lane, url, mode, model = _CLASSES["openai_wire_cached"]
    with ExitStack() as stack:
        _patches(stack)
        parent = AIAgent(api_key=_KEY, base_url=url + "?region=east", provider=lane, model=model, api_mode=mode,
                         quiet_mode=True, skip_context_files=True, skip_memory=True, session_id=_PARENT_SID)
    parent._cached_system_prompt = "SYS"
    parent._session_messages = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    _serve(parent, lane, 2048)
    try:
        assert parent.base_url == url and parent._client_kwargs["default_query"] == {"region": "east"}
        assert fork.fork_eligible(parent, _rt("openai_wire_cached"), {}) == (False, "same_lane")
    finally:
        parent.close()


@pytest.mark.parametrize("provider,url", [
    ("someproxy", "https://openrouter.ai./api/v1"),
    ("someproxy", "https://api.openrouter.ai./api/v1"),
    ("local-relay", "http://localhost.:18899/v1"),
])
def test_root_dot_host_is_still_excluded(provider, url):
    agent = SimpleNamespace(provider=provider, base_url=url, api_mode="chat_completions")
    assert rh.direct_api_lane(agent) == ""


def test_root_dot_is_stripped_in_relay_origin_and_endpoint_compare():
    assert rh._relay_origin("http://localhost.:18810/v1") == rh._relay_origin("http://127.0.0.1:18810/v1")
    assert fork._endpoint_key("https://api.refuseless.com./v1/") == fork._endpoint_key("https://api.refuseless.com/v1")
    assert fork._endpoint_key("https://u@api.refuseless.com.:443/v1") == "https://u@api.refuseless.com:443/v1"
