"""t_cbd87e59 r3 contract (owner, Discord 1580367785169526917): a requested fork is a real fork or a
refusal with one line; a brief-only child exists only when asked for by name.

One row per reason the builder can refuse a fork for. Each row drives the real ``_build_child_agent``
choke point and asserts that no child agent was constructed and the exact line the caller gets. A
second test walks the reasons the source can produce and fails if one has no row here.
"""
from __future__ import annotations

import ast
import inspect
import json
from types import SimpleNamespace

import pytest

from agent.subagents import spawn as dt
from tools import delegate_tool_fork as fork

_TAIL = "; drop the override to fork, or report this line; a brief-only child only when the person asked for one by name"
# Literal lines, not computed from the module: a changed line is a contract change.
ROWS = {
    "fork_depth": "fork refused: a fork cannot fork again" + _TAIL,
    "same_lane": "fork refused: forks are not available on this lane yet" + _TAIL,
    "bridge_fork_key": ("fork refused: no per-child bridge fork key can be formed for this fork (claude-bpx reads "
                        "hermes-sess:<parent>-fork-<child id>, child id [A-Za-z0-9_.]{1,64}, 96 chars in all)" + _TAIL),
    "same_model": "fork refused: a fork cannot change model" + _TAIL,
    "cut_route_unservable": ("fork refused: the parent's last finished turn was cached on another model or lane than "
                             "the one it runs on now (a fallback in the turn), so the fork cannot read that cache" + _TAIL),
    "seat_known": "fork refused: the parent's seat is unknown, so the fork cannot read its cache" + _TAIL,
    "credential": "fork refused: the parent sends a different key than the one the fork would be built with" + _TAIL,
    "warm": "fork refused: the parent's cache is cold" + _TAIL,
    "turn_complete": "fork refused: the parent has no complete turn to fork from" + _TAIL,
    "same_request_params": "fork refused: the fork's request parameters would differ from the parent's" + _TAIL,
    "explicit_child_route": "fork refused: a fork cannot change model, provider or effort" + _TAIL,
    "pin_refused": "fork refused: the relay refused the parent's seat for the fork" + _TAIL,
    "out_of_credits": ("fork refused: the parent's lane is out of credits (HTTP 402), so the fork's first call was not "
                       "served" + _TAIL),
    "bridge_seed_refused": ("fork refused: the bridge cannot seed the fork from the parent's session, so it would run "
                            "without the parent's cache" + _TAIL),
}


def _tail(reason, lane="claude-elr"):
    """t_ffb9bf3e: the lane and a stable reason token ride at the end of every refusal a caller gets."""
    return f" [lane={lane} reason={reason}]"


def _parent():
    return SimpleNamespace(provider="claude-elr", model="claude-fable-5-2", base_url="http://x", api_key="k",
                           api_mode="anthropic_messages", reasoning_config=None, session_id="sid-parent",
                           _delegate_depth=0, _fallback_chain=[], request_overrides={}, _client_kwargs={},
                           _session_messages=[], enabled_toolsets=["file"], _cached_system_prompt="SYS",
                           _cached_system_prompt_static="SYS", tools=[], _cache_ttl=None, max_tokens=None,
                           ephemeral_system_prompt=None, prefill_messages=None)


@pytest.fixture
def built(monkeypatch):
    constructed: list = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kw: constructed.append(kw))
    return constructed


def _build(**extra):
    return dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=3,
                                 task_count=1, parent_agent=_parent(), inherit_context=True, **extra)


@pytest.mark.parametrize("reason", [r for r in ROWS if r not in ("explicit_child_route", "pin_refused", "out_of_credits",
                                                                 "bridge_seed_refused")])
def test_each_ineligible_reason_is_refused_with_its_line_and_no_child(monkeypatch, built, reason):
    monkeypatch.setattr(fork, "fork_eligible", lambda *a, **k: (False, reason))
    with pytest.raises(fork.ForkRefused) as exc:
        _build()
    assert str(exc.value) == ROWS[reason] + _tail(reason) and exc.value.reason == reason
    assert built == []


def test_model_provider_override_is_refused_with_its_line_and_no_child(monkeypatch, built):
    monkeypatch.setattr(fork, "fork_eligible", lambda *a, **k: (True, ""))
    with pytest.raises(fork.ForkRefused) as exc:
        _build(explicit_child_route=True)
    assert str(exc.value) == ROWS["explicit_child_route"] + _tail("explicit_child_route")
    assert built == []


def test_refused_seat_pin_ends_the_child_with_its_line():
    """pin_refused happens at the first request; the child ends with the line and is never rebuilt."""
    agent = SimpleNamespace(_inherit_mode="fork", provider="claude-alr", _fork_pin_armed=True, _fork_pin_sent=True)
    error = SimpleNamespace(status_code=503, response=SimpleNamespace(headers={"x-pool-pin-refused": "drain"}))
    with pytest.raises(fork.ForkPinRefused) as exc:
        fork.raise_if_fork_pin_refused(agent, error)
    # t_855481e7: the line names the relay's stated cause, so the caller can decide to wait or go brief-only;
    # t_ffb9bf3e: and ends with the lane and the reason token.
    assert str(exc.value) == (ROWS["pin_refused"].replace(" for the fork;", " for the fork (drain);")
                              + " [lane=claude-alr reason=pin_refused]")
    assert exc.value.reason == "pin_refused:drain"


def test_delegate_task_entry_point_returns_the_one_line(monkeypatch, built):
    monkeypatch.setattr(fork, "fork_eligible", lambda *a, **k: (False, "warm"))
    out = json.loads(dt.delegate_task(goal="g", inherit_mode="fork", parent_agent=_parent()))
    assert out == {"error": ROWS["warm"] + _tail("warm")}
    assert built == []


def _reason_literals(tree: ast.AST, callee: str) -> set:
    """String constants in the first argument of every call to ``callee`` (``"x:"`` prefixes -> ``x``)."""
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and node.args
                and getattr(node.func, "attr", getattr(node.func, "id", None)) == callee):
            pending = [node.args[0]]
            while pending:   # every string the argument can evaluate to; a condition's operands are not reasons
                sub = pending.pop()
                if isinstance(sub, ast.IfExp):
                    pending += [sub.body, sub.orelse]
                elif isinstance(sub, ast.BinOp):
                    pending.append(sub.left)
                elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    found.add(sub.value.rstrip(":"))
    return found


def test_every_reason_the_code_can_produce_has_a_row():
    fork_tree = ast.parse(inspect.getsource(fork))
    reasons = set()
    for node in ast.walk(ast.parse(inspect.getsource(fork.fork_eligible))):
        if (isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple)
                and isinstance(node.value.elts[0], ast.Constant) and node.value.elts[0].value is False):
            reasons.add(node.value.elts[1].value)
    for tree in (fork_tree, ast.parse(inspect.getsource(dt))):
        reasons |= _reason_literals(tree, "refuse_fork") | _reason_literals(tree, "refusal_line")
    reasons.discard("")
    assert reasons, "the walk found no reasons"
    assert reasons - set(ROWS) == set(), f"reasons with no contract row: {sorted(reasons - set(ROWS))}"
    assert set(fork.REFUSAL_REASONS) == set(ROWS)
