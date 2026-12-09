"""A fork dispatched from a MID-TURN parent (t_2ec83623).

``delegate_task(inherit_mode="fork")`` is issued from the parent's own tool call, so the parent is
always mid-turn when it runs. The fork must be a real fork from the parent's last COMPLETED
request: routed fork, first-request seat pin armed, and its first request carries exactly the
messages of the request the parent just finished (the in-flight turn included), so it reads the
cache that request wrote. Driven through the real request path (``AIAgent.run_conversation``) with
only the provider call and the tool body stubbed.
"""
from __future__ import annotations

import copy
import json
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tools import delegate_tool_fork as fork

from tests.tools.test_delegate_tool_fork_mode import (
    _PIN, _SEAT, _anthropic_response, _build, _child_first_request, _make_parent, _patches, _warm_parent,
)


def _tool_use_response(n=1):
    return SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id=f"toolu_kestrel{n}", name="terminal", input={"command": f"ls {n}"})],
        stop_reason="tool_use", stop_sequence=None, model="claude-fable-5-1", usage=None,
    )


def _strip_cache_control(value):
    """Cache breakpoints are positional request decoration, not prefix content."""
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_strip_cache_control(v) for v in value]
    return value


def _canon(value) -> str:
    return json.dumps(_strip_cache_control(value), sort_keys=True, default=str)


def _blocks(messages):
    """The request as Anthropic caches it: one flat sequence of (role, block) in order."""
    out = []
    for m in messages:
        content = m.get("content")
        for block in ([{"type": "text", "text": content}] if isinstance(content, str) else content or []):
            out.append((m.get("role"), _canon(block)))
    return out


def _midturn_fork(parent, *, inherit_mode="fork", tool_rounds=1, prompt="Now read the Kestrel logs.", fork_clock_skew=0.0):
    """Parent turn 2: the model calls ``terminal`` ``tool_rounds`` times; while the LAST of those
    tools runs (the parent is mid-turn) a fork child is built and its first request captured,
    exactly what ``delegate_task`` does from the parent's own tool call."""
    parent_reqs: list = []
    seen: dict = {}
    calls = {"n": 0}

    def _create(kwargs, **_kw):
        parent_reqs.append(copy.deepcopy(kwargs))
        return _tool_use_response(len(parent_reqs)) if len(parent_reqs) <= tool_rounds else _anthropic_response("logs read")

    def _tool(function_name, function_args, *a, **k):
        calls["n"] += 1
        if calls["n"] == tool_rounds:
            parent.last_served_at = time.time() - 30   # the stubbed call carries no seat header
            real_time = time.time
            with patch.object(fork, "time", SimpleNamespace(time=lambda: real_time() + fork_clock_skew)):
                child = _build(parent, mode=inherit_mode)
                seen["child"] = child
                seen["request"] = _child_first_request(child)
        return json.dumps({"output": f"kestrel.log round {calls['n']}"})

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(parent, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(parent, "_anthropic_messages_create", side_effect=_create))
        stack.enter_context(patch.object(parent, "_persist_session"))
        stack.enter_context(patch.object(parent, "_save_trajectory"))
        stack.enter_context(patch.object(parent, "_cleanup_task_resources"))
        stack.enter_context(patch("model_tools.handle_function_call", side_effect=_tool))
        history = parent._session_messages or None
        parent.run_conversation(prompt, **({"conversation_history": history} if history else {}))
    return seen, parent_reqs


@pytest.mark.parametrize("tool_rounds", [1, 2])
def test_midturn_fork_is_routed_fork_with_the_seat_pin(tool_rounds):
    seen, _ = _midturn_fork(_warm_parent(), tool_rounds=tool_rounds)
    assert getattr(seen["child"], "_inherit_mode", None) == "fork"
    assert seen["request"]["extra_headers"][_PIN] == _SEAT


@pytest.mark.parametrize("tool_rounds", [1, 2])
def test_midturn_fork_first_request_is_the_parents_last_completed_request(tool_rounds):
    """Byte identity of the cached prefix: model, system, tools, thinking and EVERY content block of
    the request the parent completed last (the one whose tool call is running), the in-flight turn
    included. Only the fork frame, appended after it, is the child's own."""
    seen, parent_reqs = _midturn_fork(_warm_parent(), tool_rounds=tool_rounds)
    last_completed = parent_reqs[tool_rounds - 1]
    child_req = seen["request"]
    for key in ("model", "system", "tools", "thinking", "max_tokens"):
        assert _canon(child_req.get(key)) == _canon(last_completed.get(key)), key
    parent_blocks, child_blocks = _blocks(last_completed["messages"]), _blocks(child_req["messages"])
    assert child_blocks[: len(parent_blocks)] == parent_blocks
    assert "Now read the Kestrel logs." in json.dumps(parent_blocks)
    tail = json.dumps(child_blocks[len(parent_blocks):])
    assert "BOOMERANG FORK" in tail and "verify the canary" in tail


def test_midturn_fork_in_the_parents_first_turn_is_a_fork_not_a_fold():
    """No completed turn yet (no final answer anywhere): the last-turn cut found nothing and the
    child downgraded to the summary fold (``turn_complete``). The last completed request exists."""
    seen, parent_reqs = _midturn_fork(_make_parent())
    assert getattr(seen["child"], "_inherit_mode", None) == "fork"
    assert seen["request"]["extra_headers"][_PIN] == _SEAT
    parent_blocks = _blocks(parent_reqs[0]["messages"])
    assert _blocks(seen["request"]["messages"])[: len(parent_blocks)] == parent_blocks


def test_fork_history_prefers_the_last_request_only_when_it_extends_the_transcript():
    final = {"role": "assistant", "content": "done"}
    hist = [{"role": "user", "content": "q"}, final]
    parent = SimpleNamespace(session_id="s1", _session_messages=hist)
    # Between turns the last request stops before the final answer: keep the transcript.
    parent._fork_last_request_messages = ("s1", hist[:1])
    assert fork.fork_history(parent) == hist
    # Mid-turn it extends the transcript with the in-flight turn: use it.
    inflight = hist + [{"role": "user", "content": "next"}]
    parent._fork_last_request_messages = ("s1", inflight)
    assert fork.fork_history(parent) == inflight
    # A snapshot from another session (reset, split) is never replayed.
    parent._fork_last_request_messages = ("s0", inflight)
    assert fork.fork_history(parent) == hist
    # A parent still in its FIRST turn (no final answer yet) forks from its last request too.
    first = SimpleNamespace(session_id="s1", _session_messages=[{"role": "user", "content": "q"}],
                            _fork_last_request_messages=("s1", [{"role": "user", "content": "q"}]))
    assert fork.fork_history(first) == [{"role": "user", "content": "q"}]



@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("skew", [61.0, 0.0])
def test_fork_never_replays_an_expired_dangerous_confirmation(warm, skew):
    """Prism 804ab0ef2ed1 / ruling t_2ec83623-r1: a last request that carries a high-risk
    confirmation the parent's replay cleanup would expire is not replayed. The fork falls back
    to the last-completed-turn cut (a warm parent: still a fork, without the in-flight turn; a
    first-turn parent: no cut, so not a fork). A live confirmation is forked as usual."""
    parent = _warm_parent() if warm else _make_parent()
    seen, _ = _midturn_fork(parent, prompt="confirm shutdown", fork_clock_skew=skew)
    sent = json.dumps(seen["request"]["messages"])
    mode = getattr(seen["child"], "_inherit_mode", None)
    if skew:
        assert "confirm shutdown" not in sent
        assert (mode == "fork") is warm
    else:
        assert "confirm shutdown" in sent and mode == "fork"
    if mode == "fork":
        assert seen["request"]["extra_headers"][_PIN] == _SEAT


def test_dangerous_confirmation_predicate_reads_text_block_lists():
    from agent.replay_cleanup import is_dangerous_confirmation, strip_stale_dangerous_confirmations

    blocks = [{"type": "image", "source": {}}, {"type": "text", "text": "OK, confirm shutdown."}]
    assert is_dangerous_confirmation(blocks)
    assert not is_dangerous_confirmation([{"type": "text", "text": "read the logs"}])
    row = {"role": "user", "content": blocks, "timestamp": 1000.0}
    [out] = strip_stale_dangerous_confirmations([row], now=1061.0)
    assert "EXPIRED" in out["content"] and "confirm shutdown" not in json.dumps(out)
