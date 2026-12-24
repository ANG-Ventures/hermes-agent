"""t_855481e7: a fork child's prefix never goes to another seat or model before its first call is served.

Every attempt of the first call carries the parent's seat pin; a pin the relay states it cannot serve
(503 + ``x-relay-error-class: quota_seat|quota_model``), or a spent retry budget, refuses the fork
(``fork_ineligible reason=pin_refused:<cause>``) instead of running the fallback chain. After the first
call is served, the child behaves as before (no pin, normal fallback).
"""
from __future__ import annotations

import copy
import json
import logging
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from run_agent import AIAgent
from agent.subagents import spawn as dt
from tools import delegate_tool_fork as fork
from tests.tools.test_delegate_tool_fork_mode import _anthropic_response, _make_parent, _patches

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

PIN = "x-hermes-pin-sub"
_TAIL = ("; drop the override to fork, or report this line; a brief-only child only when the person asked for one by name"
         " [lane=claude-alr reason=pin_refused]")   # lane and reason tail (t_ffb9bf3e)


def _status_error(status, *, headers=None, message="Overloaded"):
    import anthropic
    import httpx
    response = httpx.Response(status, headers=headers or {},
                              request=httpx.Request("POST", "http://127.0.0.1:18810/anthropic/v1/messages"))
    return anthropic.APIStatusError(message, response=response, body={"error": {"type": "overloaded_error",
                                                                                 "message": message}})


def _run_fork(monkeypatch, answers, *, chain=True, parent_setup=None):
    """Build a real fork child and run it; ``answers`` yields a response or raises per request."""
    parent = _make_parent()
    parent._session_messages = [{"role": "assistant", "content": "parent context"}]
    parent._fallback_chain = [{"provider": "openai", "model": "other-model"}] if chain else []
    if parent_setup is not None:
        parent_setup(parent)
    requests, fallbacks, results = [], [], []
    answers = iter(answers)

    def send(agent, kwargs, **kw):
        requests.append({**copy.deepcopy(kwargs.get("extra_headers") or {}),
                         "_url": getattr(agent, "_anthropic_base_url", None)})
        item = next(answers)
        if isinstance(item, BaseException):
            raise item
        return _anthropic_response(item) if isinstance(item, str) else item

    class CapturedAgent(AIAgent):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._disable_streaming = True

    real_fallback = AIAgent._try_activate_fallback

    def spy_fallback(self, *a, **kw):
        fallbacks.append(kw.get("reason"))
        return real_fallback(self, *a, **kw)

    monkeypatch.setattr(fork, "fork_eligible", lambda *a: (True, ""))
    monkeypatch.setattr(fork, "request_fingerprint", lambda *a: {"system": "fixed"})
    monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **k: None)
    monkeypatch.setattr("agent.turn_interrupt_exit.interruptible_backoff_sleep", lambda *a, **k: None)
    try:
        with ExitStack() as stack:
            _patches(stack)
            stack.enter_context(patch("run_agent.AIAgent", CapturedAgent))
            stack.enter_context(patch("agent.subagents.config._load_config",
                                      return_value={"model": "w", "fallback_providers": []}))
            stack.enter_context(patch.object(AIAgent, "_anthropic_messages_create", send))
            stack.enter_context(patch.object(AIAgent, "_try_activate_fallback", spy_fallback))
            child = dt._build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                          max_iterations=4, task_count=1, parent_agent=parent,
                                          inherit_mode="fork", inherit_parent_route=True)
            results.append(dt._run_single_child(0, "verify", child, parent))
        return parent, child, requests, fallbacks, results
    finally:
        parent.close()


def test_retry_after_a_503_on_the_pinned_first_attempt_keeps_the_pin(monkeypatch):
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_status_error(503), "served"])
    assert results[0]["status"] == "completed", results[0]
    assert [h.get(PIN) for h in requests] == [parent.last_served_by, parent.last_served_by]
    assert fallbacks == []


@pytest.mark.parametrize("cls,why", [
    ("quota_model", "the parent's seat is out of quota for this model"),
    ("quota_seat", "the parent's seat is out of quota"),
])
def test_unservable_pin_refuses_the_fork_and_sends_nothing_to_another_model(monkeypatch, caplog, cls, why):
    # The refusal once the one next-seat retry is spent or not offered (t_26b73d1e: test_fork_pin_quota_next_seat).
    monkeypatch.setattr(fork, "retry_fork_on_next_seat", lambda *a: False)
    err = _status_error(503, headers={"x-relay-error-class": cls}, message="pool exhausted for this model")
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [err])
    assert results[0]["error"] == f"fork refused: the relay refused the parent's seat for the fork ({why})" + _TAIL
    assert len(requests) == 1 and requests[0][PIN] == parent.last_served_by
    assert fallbacks == []   # refused before the classifier's fallback step
    assert child.provider == "claude-alr" and child.model == parent.model
    assert f"boomerang.fork_ineligible reason=pin_refused:{cls}" in caplog.text


def test_spent_retries_refuse_the_fork_instead_of_falling_back(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_status_error(503)] * 20)
    assert results[0]["error"].startswith("fork refused: the fork's first call failed on the parent's lane and a fork never falls back")
    assert requests and all(h.get(PIN) == parent.last_served_by for h in requests)
    assert len(fallbacks) == 1   # the one fallback attempt is the refusal; no other model got a request
    assert child.provider == "claude-alr" and child.model == parent.model
    assert "boomerang.fork_ineligible reason=pin_refused:" in caplog.text


def test_with_no_fallback_left_every_retry_runs_pinned_as_today(monkeypatch):
    """No chain: the fallback step was a no-op before, so the retry budget is unchanged and never refused."""
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_status_error(503)] * 40, chain=False)
    assert len(requests) > 2 and all(h.get(PIN) == parent.last_served_by for h in requests)
    assert not results[0]["error"].startswith("fork refused")


def test_live_wake_parent_gets_the_refused_fork_outcome(monkeypatch):
    """The wake runner reads FORK_REFUSAL and delivers the wake as a notice (main's refused-fork path)."""
    refusal: list = []
    before = fork.live_parent_no_fork_count()
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda parent: True)
    monkeypatch.setattr(fork, "retry_fork_on_next_seat", lambda *a: False)   # t_26b73d1e: retry spent/not offered
    token = fork.FORK_REFUSAL.set(refusal)
    try:
        _run_fork(monkeypatch, [_status_error(503, headers={"x-relay-error-class": "quota_model"})])
    finally:
        fork.FORK_REFUSAL.reset(token)
    assert refusal == ["pin_refused:quota_model"]
    assert fork.live_parent_no_fork_count() == before + 1


def test_after_the_first_call_is_served_later_calls_are_unpinned_and_fall_back_as_today(monkeypatch):
    from agent.fork_ext.relay_headers import consume_first_request_headers
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, ["served"])
    assert results[0]["status"] == "completed", results[0]
    assert [h.get(PIN) for h in requests] == [parent.last_served_by]
    # The next request build carries no pin, and a later quota_model 503 or fallback step is not a refusal.
    child.provider = "claude-alr"
    assert consume_first_request_headers(child) == {}
    assert child._fork_pin_sent is False
    fork.raise_if_fork_pin_refused(child, _status_error(503, headers={"x-relay-error-class": "quota_model"}))
    fork.raise_if_fork_unserved(child)


@pytest.mark.parametrize("content", [None, []], ids=["invalid-shape", "empty-reply"])
def test_a_rejected_200_on_the_first_call_is_not_served_and_its_fallback_step_is_a_refusal(monkeypatch, caplog, content):
    """Served means accepted by the turn loop: a 200 the loop rejects keeps the pin and the guard."""
    from types import SimpleNamespace
    bad = SimpleNamespace(content=content, stop_reason="end_turn", stop_sequence=None, model="claude-fable-5-1", usage=None)
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [bad] * 4)
    assert results[0]["error"].startswith("fork refused: the fork's first call failed on the parent's lane"), results[0]
    assert results[0]["error"].endswith(_TAIL)
    assert len(fallbacks) == 1 and all(h.get(PIN) == parent.last_served_by for h in requests)
    assert child.provider == "claude-alr" and child.model == parent.model
    assert "boomerang.fork_ineligible reason=pin_refused:" in caplog.text


def test_a_chat_completions_pool_lane_carries_the_pin_on_every_attempt_until_served():
    """The pool lane in OpenAI mode (``_merge_pool_affinity_headers``) sends the same pin, same clearing rule."""
    from types import SimpleNamespace
    from agent.chat_completion_helpers import _merge_pool_affinity_headers
    from agent.fork_ext.relay_headers import note_first_request_served
    agent = SimpleNamespace(provider="claude-alr", api_mode="chat_completions", session_id="child-sid",
                            _first_request_extra_headers={PIN: "sub-vps-16"})
    assert _merge_pool_affinity_headers(agent, {})["extra_headers"][PIN] == "sub-vps-16"
    assert _merge_pool_affinity_headers(agent, {})["extra_headers"][PIN] == "sub-vps-16"   # the retry
    assert agent._fork_pin_sent is True
    note_first_request_served(agent)
    assert PIN not in (_merge_pool_affinity_headers(agent, {}).get("extra_headers") or {})


def _durable_fork_record(monkeypatch):
    """A real fork child of a claude-alr parent, persisted as gateway restart recovery does, then restored."""
    import json
    from gateway.session_context import restore_session_vars, set_session_vars
    parent = _make_parent()
    parent._session_messages = [{"role": "assistant", "content": "parent context"}]
    monkeypatch.setattr(fork, "fork_eligible", lambda *a: (True, ""))
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("agent.subagents.config._load_config", return_value={"model": "w", "fallback_providers": []}))
        child = dt._build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                      max_iterations=4, task_count=1, parent_agent=parent,
                                      inherit_mode="fork", inherit_parent_route=True)
    tokens = set_session_vars(platform="discord", source="gateway", chat_id="synthetic",
                              session_key="agent:main:discord:group:synthetic", session_id=parent.session_id)
    try:
        record, _ = dt._build_durable_background_spec(
            task_list=[{"goal": "verify", "inherit_mode": "fork"}], shared_context=None, top_role="leaf",
            inherit_context=True, cfg={"model": "wrong-worker-default", "fallback_providers": []},
            creds={"model": None, "provider": None, "base_url": None, "api_mode": None},
            parent_agent=parent, children=[child], session_key="agent:main:discord:group:synthetic",
            parent_session_id=parent.session_id, origin_ui_session_id="", max_iterations=4)
    finally:
        restore_session_vars(tokens)
        parent.close()
    monkeypatch.undo()
    return json.loads(json.dumps(record))


def test_the_restored_durable_record_of_a_fork_child_keeps_the_parent_route(monkeypatch):
    restored = _durable_fork_record(monkeypatch)
    assert restored["source"]["tasks"][0]["parent_route"]["source"] == "parent"


def test_a_fork_child_rebuilt_after_a_restart_is_refused_at_build_as_seat_known(monkeypatch, caplog):
    """The rebuilt parent has no served seat: the fork is refused before any request, never run unpinned."""
    from tools.delegate_detached import build_parent_and_runner
    restored = _durable_fork_record(monkeypatch)
    requests = []

    def runtime(*a, **kw):
        return {"provider": "claude-alr", "api_mode": "anthropic_messages", "api_key": "test-key",
                "base_url": "http://127.0.0.1:18810/anthropic"}

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", runtime)
    with ExitStack() as stack, caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        _patches(stack)
        stack.enter_context(patch.object(AIAgent, "_anthropic_messages_create",
                                         lambda self, kwargs, **kw: requests.append(kwargs)))
        recovered, _, rebuilt = build_parent_and_runner(restored, None, {"model": "new-worker-default"},
                                                        resolve_default=runtime, resolve_for_provider=runtime)
        try:
            data = recovered()
        finally:
            rebuilt.close()
    assert requests == []
    assert "boomerang.fork_ineligible reason=seat_known" in caplog.text, caplog.text[-2000:]
    assert "seat is unknown" in json.dumps(data), data


# ── claude-elr: which credit-relay 503 refuses the fork's unserved first call (ruling 2026-12-10 01:32) ──

_ELR_FACE = "http://127.0.0.1:18821/face/claude-elr/anthropic"
_ELR_PIN = "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"
_ELR_TAIL = ("; drop the override to fork, or report this line; "
             "a brief-only child only when the person asked for one by name [lane=claude-elr reason=pin_refused]")


def _elr_parent(parent):
    parent.provider = "claude-elr"
    parent.base_url = parent._anthropic_base_url = _ELR_FACE
    parent.last_served_by = "credit:sub-vps-6"


def _credit_503(value):
    return _status_error(503, headers={"x-pool-credit": value},
                         message=f"no eligible credit key ({value}); tried []")


def _run_elr_fork(monkeypatch, answers, **kw):
    import agent.fork_ext.relay_headers as rh
    monkeypatch.setattr(rh, "_provider_base_url", {"claude-elr": _ELR_FACE}.get)
    rh.reset_affinity_relay_origins()
    try:
        return _run_fork(monkeypatch, answers, parent_setup=_elr_parent, **kw)
    finally:
        rh.reset_affinity_relay_origins()


@pytest.mark.parametrize("value", ["exhausted", "off", "auth"])
def test_elr_key_that_cannot_serve_refuses_the_fork_with_no_second_request(monkeypatch, caplog, value):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_elr_fork(monkeypatch, [_credit_503(value)])
    assert results[0]["error"] == f"fork refused: the relay refused the parent's seat for the fork ({value})" + _ELR_TAIL
    assert [h["_url"] for h in requests] == [_ELR_PIN]   # one request, on the parent's key
    assert fallbacks == []
    assert f"boomerang.fork_ineligible reason=pin_refused:{value}" in caplog.text


@pytest.mark.parametrize("value", ["no_key", "rate_limited", "egress_down"])
def test_elr_cooldown_class_503_is_retried_on_the_parents_key_and_the_fork_runs(monkeypatch, value):
    parent, child, requests, fallbacks, results = _run_elr_fork(monkeypatch, [_credit_503(value), "served"])
    assert results[0]["status"] == "completed", results[0]
    assert [h["_url"] for h in requests] == [_ELR_PIN, _ELR_PIN]
    assert fallbacks == [] and child.provider == "claude-elr"


def test_elr_no_key_until_retries_are_spent_is_a_refusal_and_nothing_reaches_a_fallback(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_elr_fork(monkeypatch, [_credit_503("no_key")] * 20)
    assert results[0]["error"].startswith(
        "fork refused: the fork's first call failed on the parent's lane and a fork never falls back"), results[0]
    assert results[0]["error"].endswith(_ELR_TAIL)
    assert len(requests) > 1 and all(h["_url"] == _ELR_PIN for h in requests)
    assert len(fallbacks) == 1   # the one fallback step is the refusal; no other model got a request
    assert child.provider == "claude-elr" and child.model == parent.model
