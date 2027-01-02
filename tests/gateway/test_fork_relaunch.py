"""A background fork cut by a restart waits for its session's live agent and forks from it (t_dd69a5c6)."""

from __future__ import annotations

import json
import threading
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.fork_ext.relay_headers import note_main_turn_served_by
from agent.subagents import background as ad
from gateway import fork_relaunch
from run_agent import AIAgent
from tests.tools.test_delegate_tool_fork_mode import _PIN, _SEAT, _anthropic_response, _patches, _warm_parent
from tests.tools.test_fork_pin_kept_until_served import _durable_fork_record
from terminal_backends.process_registry import process_registry
from tests.tools.test_delegate_sign_grant_background import _clean_queue_and_context, _parent, _patch  # noqa: F401  (fixture)
from tools.delegate_detached import build_parent_and_runner
from tools.delegate_tool_fork import ForkRefused

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def _runtime(*_a, **_kw):
    return {"provider": "claude-alr", "api_mode": "anthropic_messages", "api_key": "test-key",
            "base_url": "http://127.0.0.1:18810/anthropic"}


def _gateway(agent=None, **kw):
    return SimpleNamespace(_running_agents={}, _agent_cache={"chat": (agent,)} if agent else {}, **kw)


def _restarted_record(monkeypatch, sid):
    record = _durable_fork_record(monkeypatch)
    record.update(delegation_id="deleg_cut", attempt={"generation": 1, "redispatch_count": 1})
    record["route"].update(session_key="chat", parent_session_id=sid)
    return record


def _unserved_live_agent():
    live = _warm_parent()
    live.last_served_by = live.last_served_at = None   # built at the boot: no answer yet
    return live


def _run(monkeypatch, gateway, record):
    """The gateway's relaunch of *record*: ``(result, requests, recovered parent)``."""
    requests = []

    init = AIAgent.__init__

    def unstreamed(agent, *args, **kwargs):
        init(agent, *args, **kwargs)
        agent._disable_streaming = True

    def send(_agent, kwargs, **_kw):
        requests.append(kwargs)
        return _anthropic_response("served")

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(AIAgent, "__init__", unstreamed))
        stack.enter_context(patch.object(AIAgent, "_anthropic_messages_create", send))
        stack.enter_context(patch.object(AIAgent, "_create_request_anthropic_client", lambda *_a, **_k: SimpleNamespace()))
        built = build_parent_and_runner(record, "CONTINUE", {}, resolve_default=_runtime, resolve_for_provider=_runtime)
        runner, _interrupt = fork_relaunch.relaunch_runner(gateway, record, built)
        try:
            assert runner.prepare() is True
            return runner(), requests, built[2]
        finally:
            built[2].close()


def test_the_relaunch_waits_for_the_sessions_next_answer_and_forks_on_its_seat(monkeypatch):
    live = _unserved_live_agent()
    record = _restarted_record(monkeypatch, live.session_id)
    gateway, looks, live_fork_view = _gateway(live), [], fork_relaunch.live_fork_view

    def look(*args):
        view = live_fork_view(*args)
        looks.append(view is not None)
        note_main_turn_served_by(live, live.provider, {"x-pool-served-by": _SEAT})   # the session answers
        return view

    monkeypatch.setattr(fork_relaunch, "live_fork_view", look)
    monkeypatch.setattr(fork_relaunch, "POLL_S", 0)
    try:
        data, requests, _ = _run(monkeypatch, gateway, record)
    finally:
        live.close()
    assert looks == [False, True]
    assert [r["status"] for r in data["results"]] == ["completed"], data
    assert requests[0]["extra_headers"][_PIN] == _SEAT
    sent = json.dumps(requests[0]["messages"])
    assert "Kestrel canary" in sent and "THIS IS ATTEMPT 2 OF THIS TASK" in sent
    assert live._active_children == []   # a stop of the session's turn does not reach the unit's fork


def test_the_relaunched_fork_runs_in_its_sessions_sandbox(monkeypatch):
    """The parent rebuilt from the record never ran a turn: its children were aliased to the "default" container."""
    live, aliases = _warm_parent(), {}
    record = _restarted_record(monkeypatch, live.session_id)
    monkeypatch.setattr("tools.terminal_tool.register_container_alias", aliases.__setitem__)
    try:
        data, _, _ = _run(monkeypatch, _gateway(live), record)
    finally:
        live.close()
    assert [r["status"] for r in data["results"]] == ["completed"], data
    assert live._current_task_id and list(aliases.values()) == [live._current_task_id]


def test_a_fork_refused_at_dispatch_stays_refused_after_a_restart(monkeypatch):
    """The caller was told it did not run; after the restart the parent has a seat, so a retry would start it."""
    specs, built, admit = [], [], False

    def body(task_index, goal, *_a, **_kw):
        return {"task_index": task_index, "status": "completed", "summary": goal, "api_calls": 1,
                "duration_seconds": 0.0, "model": "m", "exit_reason": "completed"}

    dt, child = _patch(monkeypatch, body)
    real_spec = dt._build_durable_background_spec

    def spec(**kw):
        specs.append(real_spec(**kw))
        return specs[-1]

    def build(**kw):
        if kw["inherit_mode"] == "fork" and not admit:
            raise ForkRefused("turn_complete", "claude-alr")
        built.append(kw["goal"])
        return child

    monkeypatch.setattr(dt, "_build_durable_background_spec", spec)
    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", build)
    out = json.loads(dt.delegate_task(background=True, parent_agent=_parent(), tasks=[
        {"goal": "fork the conversation", "inherit_mode": "fork"}, {"goal": "read the brief"}]))
    assert out["child_states"][0] == "refused" and built == ["read the brief"], out
    process_registry.completion_queue.get(timeout=20)

    record, admit = json.loads(json.dumps(specs[0][0])), True
    record.update(delegation_id="deleg_cut", attempt={"attempt_id": "deleg_cut:g1", "generation": 1, "redispatch_count": 1})
    run = dt.build_recovered_delegation_runner(record, "CONTINUE", _parent())
    assert fork_relaunch.relaunch_runner(_gateway(), record, (run, None, None)) == (run, None)   # no fork to wait for
    assert ad._store._restart_payload(record, 0.0, 0.0, died_before_start=False)["forks"] is False
    monkeypatch.setattr("tools.delegate_tool_routing.recover_route_parent", lambda parent, *_a, **_kw: parent)
    results = run()["results"]
    assert built == ["read the brief"] * 2
    assert [r["status"] for r in results] == ["error", "completed"]
    assert results[0]["error"] == str(ForkRefused("turn_complete", "claude-alr"))


def test_with_no_live_parent_the_refusal_says_dispatch_again(monkeypatch):
    record = _restarted_record(monkeypatch, "20261018_200000_parent")
    monkeypatch.setattr(fork_relaunch, "LIVE_PARENT_WAIT_S", 0)
    data, requests, _ = _run(monkeypatch, _gateway(), record)
    assert requests == []
    assert "dispatch it again from this session" in data["error"] and "reason=seat_known" in data["error"]


def test_another_session_in_the_same_chat_is_not_the_parent():
    live = _warm_parent()
    try:
        route = {"session_key": "chat", "parent_session_id": "the-session-before-/new"}
        assert fork_relaunch.live_fork_view(_gateway(live), route) is None
        chain = SimpleNamespace(chain=lambda sid: (sid, live.session_id))   # a compaction continued it
        live.persistence = SimpleNamespace(lineage=chain)
        assert fork_relaunch.live_fork_view(_gateway(live), route) is not None
    finally:
        live.persistence = None
        live.close()


def test_a_stop_of_the_unit_reaches_its_fork():
    from tools.delegate_tool_fork import recovered_fork_parent

    live, rebuilt = _warm_parent(), _warm_parent()
    try:
        rebuilt._live_fork_parent = live
        parent = recovered_fork_parent(rebuilt, {"inherit_mode": "fork"}, {}, None, lambda: pytest.fail("rebuilt"))
        assert parent._active_children is rebuilt._active_children
        assert parent.last_served_by == live.last_served_by
    finally:
        live.close()
        rebuilt.close()


@pytest.mark.parametrize("owner_lives,pending,reported", [(False, False, 1), (True, False, 0), (False, True, 0)])
def test_a_unit_that_runs_again_is_not_reported_as_ended(monkeypatch, owner_lives, pending, reported):
    """The ledger replay called it "outcome unknown" beside the notice that it was relaunched."""
    record = {"state": "running", "attempt": {"owner_boot_id": "2:2"}, "execution": {}}
    monkeypatch.setattr(ad._store, "is_boot_id_alive", lambda _boot: owner_lives)
    monkeypatch.setattr(ad, "relaunch_claim_pending", threading.Event())
    if pending:
        ad.relaunch_claim_pending.set()
    _done, _lost, settled = ad._canonical_evidence({"records": {"d": record}, "outbox": {}}, ["d"], None)
    assert ("d" not in settled) is bool(reported)


@pytest.mark.parametrize("draining,submitted", [(True, []), (False, ["deleg_cut"])])
def test_a_restart_during_the_wait_spends_no_relaunch(monkeypatch, tmp_path, draining, submitted):
    """Not marked submitted = the next boot's claim gives the relaunch back (claim_recoveries RC-1)."""
    record = {"delegation_id": "deleg_cut", "attempt": {"attempt_id": "deleg_cut:g1"}, "route": {"session_key": "chat"},
              "source": {"tasks": [{"goal": "g", "inherit_mode": "fork"}]}}
    started, finalized, ended = [], [], threading.Event()
    parent = SimpleNamespace()
    monkeypatch.setattr(ad._store, "claim_detached_adoptions", lambda **_k: ([], []))
    monkeypatch.setattr(ad._store, "claim_recoveries", lambda **_k: ([record], {"claimed": 1}))
    monkeypatch.setattr(ad._store, "mark_submitted", lambda did, *_a, **_k: started.append(did) or True)
    monkeypatch.setattr(ad, "_finalize", lambda did, *_a, **_k: (finalized.append(did), ended.set()))
    monkeypatch.setattr(ad, "_get_executor", lambda _n: SimpleNamespace(submit=lambda fn: (fn(), ended.set())))
    monkeypatch.setattr(fork_relaunch, "LIVE_PARENT_WAIT_S", 0)
    runner = _gateway(_draining=draining)
    ad.recover_async_delegations(
        current_boot_id="2:2", profile_home=tmp_path, max_async_children=1,
        runner_factory=lambda rec, _c: fork_relaunch.relaunch_runner(runner, rec, (lambda: {}, lambda: None, parent)))
    assert ended.is_set() and (started, finalized) == (submitted, submitted)
    with ad._records_lock:
        assert ("deleg_cut" in ad._records) is not draining   # a stopping gateway does not wait for it
        ad._records.pop("deleg_cut", None)
