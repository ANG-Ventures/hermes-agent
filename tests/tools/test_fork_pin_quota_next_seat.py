"""t_26b73d1e: a fork whose pinned first call is refused because the parent's seat is out of quota.

Measured 2026-12-15 01:52:39 (Studio, parent 20261208_022257_d44576ff on pooled claude-alr): relay 503
``pinned sub unavailable: quota_model``, sub-vps-3 Fable weekly at 99%; the chat showed "⚠️ Subagent failed
... fork refused" although the parent received and handled the same kanban event 6 s later.

1. On a POOLED affinity lane a quota refusal re-sends the first call ONCE, unpinned, under the parent's
   ``x-hermes-session`` (the seat the pool serves the parent's next request on); same model, same lane.
2. A live wake parent's refused fork hands the event to the parent: no "Subagent failed" notice, the log
   line and the fork_ineligible counter stay.
"""
from __future__ import annotations

import logging

import pytest

from tools import delegate_tool_fork as fork
from agent.subagents.progress import renders_failure_notice
from tests.tools.test_fork_pin_kept_until_served import PIN, _run_fork, _status_error

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

SESSION = "x-hermes-session"


def _quota(cls="quota_model"):
    return _status_error(503, headers={"x-relay-error-class": cls}, message="pinned sub unavailable: " + cls)


@pytest.mark.parametrize("cls", ["quota_model", "quota_seat"])
def test_quota_refusal_on_a_pooled_lane_runs_the_fork_once_more_on_the_pools_next_seat(monkeypatch, caplog, cls):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_quota(cls), "served"])
    assert results[0]["status"] == "completed", results[0]
    assert len(requests) == 2
    assert requests[0][PIN] == parent.last_served_by and requests[0][SESSION] == child.session_id
    # The retry: no pin, the PARENT's session key, so the pool routes it as the parent's next request.
    assert PIN not in requests[1] and requests[1][SESSION] == parent.session_id
    assert fallbacks == [] and child.provider == "claude-alr" and child.model == parent.model
    assert f"boomerang.fork_pin_retry cause={cls} refused_seat={parent.last_served_by}" in caplog.text
    assert "boomerang.fork_ineligible" not in caplog.text


def test_after_the_retry_is_served_later_calls_carry_the_childs_own_headers(monkeypatch):
    from agent.fork_ext.relay_headers import consume_first_request_headers
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_quota(), "served"])
    assert results[0]["status"] == "completed", results[0]
    child.provider = "claude-alr"
    assert consume_first_request_headers(child) == {} and child._fork_pin_sent is False


def test_a_retry_that_fails_too_refuses_the_fork_and_never_reaches_another_model(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_quota()] * 20)
    assert results[0]["error"].startswith("fork refused:"), results[0]
    assert requests[0][PIN] == parent.last_served_by
    assert len(requests) == 2 and PIN not in requests[1] and requests[1][SESSION] == parent.session_id
    assert caplog.text.count("boomerang.fork_pin_retry") == 1   # once, never a second time
    assert child.provider == "claude-alr" and child.model == parent.model   # t_855481e7: no other model
    assert fallbacks == []   # refused before any fallback step
    assert "boomerang.fork_ineligible reason=pin_refused:" in caplog.text


def test_a_non_quota_pin_refusal_is_not_retried(monkeypatch, caplog):
    err = _status_error(503, message="pinned sub unavailable: drain; a pinned request is never re-routed")
    err.body = {"error": "pinned sub unavailable: drain; a pinned request is never re-routed"}
    with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [err])
    assert results[0]["error"].startswith("fork refused: the relay refused the parent's seat"), results[0]
    assert len(requests) == 1 and "boomerang.fork_pin_retry" not in caplog.text


def test_retry_rule_is_pooled_affinity_lanes_and_quota_causes_only():
    def child(provider, **kw):
        return type("C", (), {"provider": provider, "_fork_parent_session_id": "p1", "session_id": "c1",
                              "_first_request_extra_headers": {PIN: "sub-vps-3"}, **kw})()
    assert fork.retry_fork_on_next_seat(child("claude-alr"), "quota_model") is True
    assert fork.retry_fork_on_next_seat(child("claude-alr", _fork_pin_retried=True), "quota_model") is False
    assert fork.retry_fork_on_next_seat(child("claude-alr"), "drain") is False
    assert fork.retry_fork_on_next_seat(child("claude-alx-12"), "quota_model") is False   # pinned seat face
    assert fork.retry_fork_on_next_seat(child("claude-dtlr"), "quota_model") is False     # lane relay: no session key
    assert fork.retry_fork_on_next_seat(child("claude-alr", _fork_parent_session_id=None), "quota_model") is False


def test_live_wake_parent_refusal_posts_no_failure_notice_but_keeps_log_and_counter(monkeypatch, caplog):
    events: list = []

    def setup(parent):
        parent.tool_progress_callback = lambda event, *a, **kw: events.append((event, kw))

    refusal: list = []
    before = fork.live_parent_no_fork_count()
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda parent: True)
    token = fork.FORK_REFUSAL.set(refusal)
    try:
        with caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
            _run_fork(monkeypatch, [_quota()] * 20, parent_setup=setup)
    finally:
        fork.FORK_REFUSAL.reset(token)
    assert refusal and refusal[0].startswith("pin_refused:")
    assert fork.live_parent_no_fork_count() == before + 1
    assert "boomerang.fork_ineligible reason=pin_refused:" in caplog.text
    done = [kw for ev, kw in events if ev == "subagent.complete"]
    assert done and done[-1]["status"] == "error" and done[-1]["handed_to_parent"] is True
    assert not renders_failure_notice(done[-1])


def test_a_refused_fork_of_a_tool_call_parent_still_posts_the_notice(monkeypatch):
    events: list = []

    def setup(parent):
        parent.tool_progress_callback = lambda event, *a, **kw: events.append((event, kw))

    _run_fork(monkeypatch, [_quota()] * 20, parent_setup=setup)
    done = [kw for ev, kw in events if ev == "subagent.complete"]
    assert done and "handed_to_parent" not in done[-1] and renders_failure_notice(done[-1])


@pytest.mark.parametrize("handed,expected", [(True, 0), (False, 1)])
def test_gateway_notice_skips_an_event_handed_to_the_parent(handed, expected):
    from types import SimpleNamespace
    from unittest.mock import patch

    from gateway.run_turn_runner import TurnRunner

    tr = object.__new__(TurnRunner)
    tr._ctx = SimpleNamespace(_run_still_current=lambda: True, user_config={},
                              source=SimpleNamespace(platform="discord"))
    calls: list = []
    kw = {"status": "error", "goal": "wake", "summary": "", **({"handed_to_parent": True} if handed else {})}
    with patch("gateway.warning_notifications.render_notification", lambda *a, **k: calls.append(a)):
        tr._progress_subagent_notice("fork refused: the relay refused the parent's seat for the fork", kw)
    assert len(calls) == expected


@pytest.mark.parametrize("chain", [True, False])
@pytest.mark.parametrize("second", ["503", "quota"])
def test_a_failed_retry_refuses_at_once_and_never_sends_a_third_time(monkeypatch, second, chain):
    """Prism 48b078753d83: a retryable 503 on the unpinned retry used to fall into ordinary backoff and send the
    inherited prefix a third time, so the child could run; with no fallback chain a second quota refusal did too."""
    err = _status_error(503) if second == "503" else _quota()
    parent, child, requests, fallbacks, results = _run_fork(monkeypatch, [_quota(), err, "served"], chain=chain)
    assert results[0]["error"].startswith("fork refused:"), results[0]
    assert len(requests) == 2 and fallbacks == []
