"""Boomerang v2 P2 (spec 2026-10-18 §5.1/§5.2): ``inherit_mode="fork"``.

INV-2: a fork child's first request is byte-identical to the parent's next request
through the parent's last complete turn, or the fork downgrades to the v1 fold with
``boomerang.fork_ineligible reason=<...>``. Driven through the REAL request path
(``AIAgent.run_conversation`` -> assemble -> ``_build_api_kwargs`` -> transport) with
only the provider call patched.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from tools.delegate_tool import _build_child_agent

_TOOLS = [
    {"type": "function", "function": {"name": n, "description": f"{n} tool",
                                       "parameters": {"type": "object", "properties": {}}}}
    for n in ("read_file", "terminal")
]
_SEAT = "sub-vps-16"
_PIN = "x-hermes-pin-sub"


def _anthropic_response(text):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", stop_sequence=None,
        model="claude-fable-5-1", usage=None,
    )


def _patches(stack):
    stack.enter_context(patch("model_tools.get_tool_definitions", return_value=copy.deepcopy(_TOOLS)))
    stack.enter_context(patch("model_tools.check_toolset_requirements", return_value={}))
    stack.enter_context(patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()))
    stack.enter_context(patch("run_agent.OpenAI", return_value=MagicMock()))


def _wire_agent(agent, model="claude-fable-5-1"):
    agent.provider, agent.model, agent.api_mode = "claude-alr", model, "anthropic_messages"
    agent.base_url = agent._anthropic_base_url = "http://127.0.0.1:18810/anthropic"
    agent._anthropic_api_key = "test-key"  # gitleaks:allow (dummy)
    agent._anthropic_client = MagicMock()
    agent._is_anthropic_oauth = False
    agent.client = MagicMock()
    agent.save_trajectories = False
    return agent


def _make_parent():
    with ExitStack() as stack:
        _patches(stack)
        parent = AIAgent(
            api_key="test-key", base_url="http://127.0.0.1:18810/anthropic", provider="claude-alr",
            model="claude-fable-5-1", api_mode="anthropic_messages", quiet_mode=True,
            skip_context_files=True, skip_memory=True, session_id="20261018_200000_parent",
        )
    _wire_agent(parent)
    parent._cache_ttl = "1h"
    parent.last_served_by = _SEAT
    parent.last_served_at = time.time() - 60
    parent._last_cache_creation_split = {"1h": 1000, "5m": 0}
    return parent


def _run(agent, text, history=None):
    """One real turn; returns (result, [captured provider kwargs])."""
    captured = []

    def _create(kwargs, **_kw):
        captured.append(copy.deepcopy(kwargs))
        return _anthropic_response(f"reply to {text[:20]}")

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(agent, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(agent, "_anthropic_messages_create", side_effect=_create))
        stack.enter_context(patch.object(agent, "_persist_session"))
        stack.enter_context(patch.object(agent, "_save_trajectory"))
        stack.enter_context(patch.object(agent, "_cleanup_task_resources"))
        kwargs = {} if history is None else {"conversation_history": history}
        result = agent.run_conversation(text, **kwargs)
    return result, captured


def _warm_parent():
    """A parent with one completed turn whose live transcript is on ``_session_messages``."""
    parent = _make_parent()
    result, _ = _run(parent, "The Kestrel canary is at 12 percent.")
    parent._session_messages = result["messages"]
    return parent


def _build(parent, *, mode="fork", model=None, cfg=None):
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("tools.delegate_tool._load_config", return_value=cfg or {}))
        child = _build_child_agent(
            task_index=0, goal="verify the canary", context=None, toolsets=None, model=model,
            max_iterations=5, task_count=1, parent_agent=parent, inherit_mode=mode,
        )
    return _wire_agent(child, model=child.model) if child.provider == "claude-alr" else child


def _child_first_request(child, goal="verify the canary"):
    user_message, history = fork.fork_run_inputs(child, goal)
    _, captured = _run(child, user_message, history)
    return captured[0]


def _prefix_digest(kwargs):
    """sha256 over everything the cache prefix covers: system, tools, thinking, model,
    and the message array through the parent's last turn (the trailing user row is the
    only part that may differ)."""
    body = {k: kwargs.get(k) for k in ("model", "system", "tools", "thinking", "max_tokens")}
    body["messages"] = kwargs["messages"][:-1]
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


# ── INV-2 byte identity ────────────────────────────────────────────────────


def test_fork_first_request_prefix_byte_identical_to_parent_next_request():
    parent = _warm_parent()
    child = _build(parent)
    assert getattr(child, "_inherit_mode", None) == "fork"
    child_req = _child_first_request(child)
    _, parent_next = _run(parent, "and the next thing", parent._session_messages)
    assert _prefix_digest(child_req) == _prefix_digest(parent_next[0])
    assert child_req["messages"][-1]["role"] == "user"
    tail = json.dumps(child_req["messages"][-1], default=str)
    assert "BOOMERANG FORK" in tail and "verify the canary" in tail
    assert child_req["extra_headers"][_PIN] == _SEAT


def test_mid_turn_fork_over_merged_user_pair_matches_parent_wire():
    """t_b3f81064: an async delegation result row followed by the next user turn is a durable
    user;user pair the per-request repair merges in place. A fork dispatched during that turn
    copies ``_session_messages``; it must hold the repaired rows the parent sent, not the
    pre-repair list whose shared dict already carries the merged text (the child re-merged it
    and duplicated the absorbed turn: live read_share 0.716)."""
    parent = _make_parent()
    history = [
        {"role": "user", "content": "The Kestrel canary is at 12 percent."},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": "[Delegation deleg_fd0433aa completed]\nrow-4 result: green.",
         "display_kind": "async_delegation_complete", "display_metadata": {"delegation_id": "deleg_fd0433aa"}},
        {"role": "user", "content": "Good. What about the Heron?"},
        {"role": "assistant", "content": "Heron is fine."},
    ]
    tool_use = SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id="toolu_01", name="read_file", input={"path": "/nonexistent"})],
        stop_reason="tool_use", stop_sequence=None, model="claude-fable-5-1", usage=None)
    captured, snap = [], {}

    def _create(kwargs, **_kw):
        captured.append(copy.deepcopy(kwargs))
        if len(captured) == 1:  # the delegate_task of this response runs before the tool round ends
            snap["session_messages"] = copy.deepcopy(parent._session_messages)
            return tool_use
        return _anthropic_response("done")

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(parent, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(parent, "_anthropic_messages_create", side_effect=_create))
        stack.enter_context(patch.object(parent, "_save_trajectory"))
        stack.enter_context(patch.object(parent, "_cleanup_task_resources"))
        stack.enter_context(patch("model_tools.handle_function_call", return_value="no such file"))
        parent.run_conversation("Fork a child to verify the canary.", conversation_history=copy.deepcopy(history))
    parent._session_messages = snap["session_messages"]
    parent._fork_turn_in_flight = True
    child = _build(parent)
    assert child._inherit_mode == "fork"
    child_req = _child_first_request(child)
    parent_msgs, child_msgs = captured[0]["messages"], child_req["messages"]
    cut = len(child_msgs) - 1  # everything before the frame turn is the inherited prefix

    def _bytes(msgs):  # cache breakpoints sit on each request's own tail; compare everything else
        def _strip(o):
            if isinstance(o, dict):
                return {k: _strip(v) for k, v in o.items() if k != "cache_control"}
            return [_strip(v) for v in o] if isinstance(o, list) else o
        return json.dumps(_strip(msgs), sort_keys=True, default=str)

    assert _bytes(child_msgs[:cut]) == _bytes(parent_msgs[:cut])
    assert json.dumps(child_msgs).count("What about the Heron?") == 1


def test_fork_prefix_drops_only_rows_the_survivor_already_folded():
    """t_a8bd8222: read-only on the parent's rows; a pair the repair has not merged stays as it is."""
    from agent.message_metadata import MERGED_TURN_PREFIX

    done = {"role": "assistant", "content": "ok"}
    a, b = {"role": "user", "content": "A"}, {"role": "user", "content": "B"}
    c = {"role": "user", "content": "C"}
    assert fork.fork_prefix_messages([a, b, done]) == [a, b, done]  # not merged yet: the child repairs it
    s = {"role": "user", "content": "A\n\nB\n\nC", MERGED_TURN_PREFIX: "A\n\nB"}  # survivor that folded b and c
    before = copy.deepcopy([s, b, c, done])
    assert fork.fork_prefix_messages([s, b, c, done]) == [s, done]
    assert [s, b, c, done] == before
    other = {"role": "user", "content": "D"}  # text the survivor never absorbed stays
    assert fork.fork_prefix_messages([s, other, done]) == [s, other, done]


@pytest.mark.parametrize("mode", ["fork", None])
def test_parent_route_policy_survives_eligible_fork_and_fresh(mode):
    parent = _warm_parent()
    parent._fallback_chain = [{"provider": "openai", "model": "cross-vendor"}]
    parent.request_overrides = {"extra_body": {"nonce": "parent"}}
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("tools.delegate_tool._load_config", return_value={
            "model": "worker-default", "fallback_providers": []}))
        child = _build_child_agent(
            task_index=0, goal="verify inherited route", context=None, toolsets=None,
            model="worker-default", override_provider="wrong-default-provider", max_iterations=5,
            task_count=1, parent_agent=parent, inherit_mode=mode, inherit_parent_route=True,
        )
    try:
        assert (child.provider, child.model) == (parent.provider, parent.model)
        assert child._fallback_chain == parent._fallback_chain
        if mode == "fork":
            assert child._inherit_mode == "fork"
        child._fallback_chain[0]["model"] = "child-only"
        assert parent._fallback_chain[0]["model"] == "cross-vendor"
        child.request_overrides["extra_body"]["nonce"] = "child"
        assert parent.request_overrides["extra_body"]["nonce"] == "parent"
    finally:
        child.close()
        parent.close()


def test_fork_prefix_stops_at_last_complete_assistant_turn():
    """D-8: a delegate_task issued mid-turn sees the in-flight user row (and possibly an
    unfinished tool round) after the last complete assistant turn; none of it is copied."""
    parent = _warm_parent()
    completed = list(parent._session_messages)
    parent._session_messages = completed + [
        {"role": "user", "content": "IN_FLIGHT_MARKER now delegate it"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c9", "type": "function", "function": {"name": "delegate_task", "arguments": "{}"}}]},
    ]
    child = _build(parent)
    assert child._inherit_mode == "fork"
    child_req = _child_first_request(child)
    assert "IN_FLIGHT_MARKER" not in json.dumps(child_req["messages"], default=str)
    _, parent_next = _run(parent, "and the next thing", completed)
    assert _prefix_digest(child_req) == _prefix_digest(parent_next[0])


def test_one_system_byte_mutation_downgrades_with_log_line(caplog):
    parent = _warm_parent()
    real_overlay = fork.apply_fork_overlay

    def _mutating_overlay(child, parent_agent):
        undo = real_overlay(child, parent_agent)
        child._cached_system_prompt = parent_agent._cached_system_prompt[:-1] + "X"
        return undo

    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    with patch.object(fork, "apply_fork_overlay", _mutating_overlay), pytest.raises(fork.ForkRefused) as exc:
        _build(parent)
    assert "boomerang.fork_ineligible reason=same_request_params:system_prompt" in caplog.text
    # t_cbd87e59 r3: refused with one line, never rebuilt fresh or as a fold.
    assert str(exc.value) == fork.refusal_line("same_request_params")


# ── AC-10: forced parent model ─────────────────────────────────────────────


def test_fork_forces_parent_model_over_delegation_model():
    parent = _warm_parent()
    child = _build(parent, model="claude-opus-5-5", cfg={"model": "claude-opus-5-5"})
    assert getattr(child, "_inherit_mode", None) == "fork"
    assert _child_first_request(child)["model"] == "claude-fable-5-1"


# ── one test per eligibility reason ────────────────────────────────────────

_ALR_URL = "http://127.0.0.1:18818/anthropic"  # fork_eligible fails closed without a relay origin


def _eligible_parent(**overrides):
    parent = SimpleNamespace(
        provider="claude-alr", model="claude-fable-5-1", _delegate_depth=0, side_agent=False,
        base_url=_ALR_URL, api_mode="anthropic_messages",
        last_served_by=_SEAT, last_served_at=1_000_000.0, _cache_ttl="1h",
        _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        ephemeral_system_prompt=None, tools=[], session_id="s",
        _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}],
    )
    for k, v in overrides.items():
        setattr(parent, k, v)
    return parent


_RT = {"provider": "claude-alr", "model": "claude-fable-5-1", "base_url": _ALR_URL, "api_mode": "anthropic_messages"}
_NOW = 1_000_000.0 + 60


@pytest.mark.parametrize(
    "overrides,rt,cfg,now,reason",
    [
        ({}, {**_RT, "provider": "openrouter"}, {}, _NOW, "same_lane"),
        ({"provider": "openrouter"}, {**_RT, "provider": "openrouter"}, {}, _NOW, "same_lane"),
        ({}, {**_RT, "model": "claude-opus-5-5"}, {}, _NOW, "same_model"),
        ({"_cached_system_prompt": None}, _RT, {}, _NOW, "same_request_params"),
        ({"_session_messages": [{"role": "user", "content": "u"}]}, _RT, {}, _NOW, "turn_complete"),
        ({"_session_messages": [
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "x"}}]},
            {"role": "assistant", "content": "a"},
        ]}, _RT, {}, _NOW, "turn_complete"),
        ({"last_served_by": None}, _RT, {}, _NOW, "seat_known"),
        ({}, _RT, {}, 1_000_000.0 + 56 * 60, "warm"),  # 1h parent at 56 min
        ({"_last_cache_creation_split": {"1h": 0, "5m": 10}}, _RT, {}, 1_000_000.0 + 6 * 60, "warm"),  # 5m at 6 min
        ({"_delegate_depth": 1, "side_agent": True}, _RT, {}, _NOW, "fork_depth"),
    ],
)
def test_each_eligibility_predicate_has_its_own_reason(overrides, rt, cfg, now, reason):
    assert fork.fork_eligible(_eligible_parent(**overrides), rt, cfg, now=now) == (False, reason)


def test_eligible_parent_is_eligible():
    assert fork.fork_eligible(_eligible_parent(), _RT, {}, now=_NOW) == (True, "")


def test_prefix_larger_than_child_window_is_still_eligible():
    """No prefix ceiling (Ace 2026-10-21, supersedes D-9): a parent prefix far above 0.6x the
    child's window, and a legacy ``fork_max_prefix_tokens`` knob, do not refuse the fork."""
    from agent.model_metadata import estimate_messages_tokens_rough, get_model_context_length

    window = get_model_context_length(_RT["model"])
    big = [{"role": "user", "content": "x" * (window * 4)}, {"role": "assistant", "content": "a"}]
    assert estimate_messages_tokens_rough(big) > window * 0.6
    parent = _eligible_parent(_session_messages=big)
    assert fork.fork_eligible(parent, _RT, {}, now=_NOW) == (True, "")
    assert fork.fork_eligible(parent, _RT, {"boomerang": {"fork_max_prefix_tokens": 1}}, now=_NOW) == (True, "")


def test_fork_child_over_compaction_threshold_compacts_on_first_turn():
    """A fork child whose inherited prefix + task is over its compaction threshold runs the
    same turn-loop compaction the parent would (``agent/turn_preflight.py::
    compress_after_tool_results`` -> ``ContextCompressor.should_compress`` against
    ``threshold_tokens``), on its first turn, and completes instead of erroring."""
    parent = _warm_parent()
    window = parent.context_compressor.context_length
    parent._session_messages = [
        {"role": "user", "content": "y" * (window * 3)},
        {"role": "assistant", "content": "noted"},
    ]
    child = _build(parent)
    assert child._inherit_mode == "fork"
    threshold = child.context_compressor.threshold_tokens
    assert 0 < threshold < window
    user_message, history = fork.fork_run_inputs(child, "verify the canary")

    responses = iter([
        SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", id="toolu_1", name="read_file",
                                     input={"path": "/nonexistent/fork-compaction-probe"})],
            stop_reason="tool_use", stop_sequence=None, model="claude-fable-5-1",
            usage=SimpleNamespace(input_tokens=threshold + 50_000, output_tokens=10,
                                  cache_read_input_tokens=0, cache_creation_input_tokens=0),
        ),
        _anthropic_response("canary verified"),
    ])
    captured = []

    def _create(kwargs, **_kw):
        captured.append(json.dumps(kwargs["messages"], default=str))
        return next(responses)

    def _compress(messages, system_message, **kw):
        start = max(i for i, m in enumerate(messages) if m.get("role") == "user" and "BOOMERANG FORK" in str(m.get("content")))
        return messages[start:], child._cached_system_prompt

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(child, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(child, "_anthropic_messages_create", side_effect=_create))
        mock_compress = stack.enter_context(patch.object(child, "_compress_context", side_effect=_compress))
        stack.enter_context(patch.object(child, "_persist_session"))
        stack.enter_context(patch.object(child, "_save_trajectory"))
        stack.enter_context(patch.object(child, "_cleanup_task_resources"))
        result = child.run_conversation(user_message, conversation_history=history)

    assert mock_compress.called, "fork child over threshold never compacted"
    assert result.get("failed") is not True
    assert result["completed"] is True
    assert result["final_response"] == "canary verified"
    # First request carried the full inherited prefix (warm read); the one after compaction did not.
    assert len(captured) == 2
    assert "y" * 1000 in captured[0] and "y" * 1000 not in captured[1]


def test_warm_uses_usage_split_over_cache_ttl():
    # _cache_ttl says 5m, the last response wrote 1h (apx): 10 minutes old is still warm.
    parent = _eligible_parent(_cache_ttl="5m")
    assert fork.fork_eligible(parent, _RT, {}, now=1_000_000.0 + 600) == (True, "")


def test_5m_parent_never_forks_even_fresh():
    parent = _eligible_parent(_last_cache_creation_split={"1h": 0, "5m": 10})
    assert fork.fork_eligible(parent, _RT, {}, now=1_000_000.0 + 1) == (False, "warm")


def test_ineligible_fork_is_refused_and_logs(caplog):
    """t_cbd87e59 r3: a fork that is not possible is refused with one line (no child, no fold)."""
    parent = _warm_parent()
    parent.last_served_at = time.time() - 56 * 60
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    with pytest.raises(fork.ForkRefused) as exc:
        _build(parent)
    assert "boomerang.fork_ineligible reason=warm" in caplog.text
    assert exc.value.reason == "warm" and "\n" not in str(exc.value)


# ── D-16 / D-2 resolution ──────────────────────────────────────────────────


def test_branch_is_fork():
    parent = _warm_parent()
    a, b = _build(parent, mode="fork"), _build(parent, mode="branch")
    assert a._inherit_mode == b._inherit_mode == "fork"
    assert _prefix_digest(_child_first_request(a)) == _prefix_digest(_child_first_request(b))


@pytest.mark.parametrize(
    "inherit_context,inherit_mode,expected",
    [(None, None, None), (False, None, None), (True, None, "fork"), (None, "branch", "fork"),
     (True, "fork", "fork")],
)
def test_resolve_inherit_mode(inherit_context, inherit_mode, expected):
    assert fork.resolve_inherit_mode(inherit_context, inherit_mode) == expected


@pytest.mark.parametrize("mode", ["clone", "summ" + "ary", "Summ" + "ary "])
def test_unknown_or_removed_mode_is_refused_with_one_line_naming_the_replacement(mode):
    """t_cbd87e59: the fold mode is deleted; asking for it is refused, naming 'fork' and the brief."""
    with pytest.raises(ValueError) as exc:
        fork.resolve_inherit_mode(True, mode)
    msg = str(exc.value)
    assert "\n" not in msg and "'fork'" in msg and "goal/context" in msg


# ── INV-1: no new params -> byte-identical construction ────────────────────


def _construction_kwargs(**extra):
    parent = _warm_parent()
    captured = {}
    real = AIAgent

    def _spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("tools.delegate_tool._load_config", return_value={}))
        stack.enter_context(patch("run_agent.AIAgent", side_effect=_spy))
        _build_child_agent(
            task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=5,
            task_count=1, parent_agent=parent, **extra,
        )
    drop = {"thinking_callback", "tool_progress_callback", "session_db", "credential_pool", "ephemeral_system_prompt"}
    return {k: v for k, v in captured.items() if k not in drop}


def test_no_inherit_mode_builds_identical_kwargs_to_explicit_none():
    assert _construction_kwargs() == _construction_kwargs(inherit_mode=None)


def test_inherit_context_true_without_mode_is_a_fork():
    """t_cbd87e59: the implicit default (inherit_context=true, no mode) was the fold; it is a fork."""
    assert fork.resolve_inherit_mode(True, None) == "fork"
    assert _construction_kwargs(inherit_context=True) == _construction_kwargs(inherit_mode="fork")


# ── D-17 / D-18 ────────────────────────────────────────────────────────────


def test_fork_child_cannot_fork_again(caplog):
    parent = _warm_parent()
    child = _build(parent)
    child._session_messages = parent._session_messages
    child.last_served_by, child.last_served_at = _SEAT, time.time()
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    with pytest.raises(fork.ForkRefused) as exc:
        _build(child)
    assert "boomerang.fork_ineligible reason=fork_depth" in caplog.text
    assert exc.value.reason == "fork_depth"


def test_fork_child_has_no_clarify():
    child = _build(_warm_parent())
    assert child._inherit_mode == "fork"
    assert getattr(child, "clarify_callback", None) is None


# ── fork-fan RC-8: per-child attribution on the ineligible line ────────────


def test_log_ineligible_carries_delegation_and_task_after_existing_fields(caplog):
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    fork.log_ineligible("warm", SimpleNamespace(session_id="20261107_000000_p"), delegation_id="deleg_ab12", task_index=3)
    rec = [r.getMessage() for r in caplog.records if "fork_ineligible" in r.getMessage()][-1]
    assert rec == ("boomerang.fork_ineligible reason=warm parent_session=20261107_000000_p "
                   "delegation=deleg_ab12 task=3")


def test_log_ineligible_without_ids_is_unchanged(caplog):
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    fork.log_ineligible("no_live_parent", SimpleNamespace(session_id="s1"))
    rec = [r.getMessage() for r in caplog.records if "fork_ineligible" in r.getMessage()][-1]
    assert rec == "boomerang.fork_ineligible reason=no_live_parent parent_session=s1"


def test_build_child_downgrade_line_names_its_delegation_and_task(caplog):
    parent = _warm_parent()
    child = _build(parent)
    child._session_messages = parent._session_messages
    child.last_served_by, child.last_served_at = _SEAT, time.time()
    caplog.set_level(logging.INFO, logger="tools.delegate_tool")
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("tools.delegate_tool._load_config", return_value={}))
        stack.enter_context(pytest.raises(fork.ForkRefused))
        _build_child_agent(
            task_index=2, goal="verify the canary", context=None, toolsets=None, model=None,
            max_iterations=5, task_count=3, parent_agent=child, inherit_mode="fork", delegation_id="deleg_feed",
        )
    assert "boomerang.fork_ineligible reason=fork_depth" in caplog.text
    assert "delegation=deleg_feed task=2" in caplog.text
