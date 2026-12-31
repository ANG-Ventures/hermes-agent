"""One ledger row per card event says what happened, why, when, and what ran (t_54a213a4).

Real temp board, queue, ``run_entry``, child runner and executor; ``delegate_task`` is the seam. The rows are read from
the terminal ledger file itself.
"""
from __future__ import annotations

import ast
import asyncio
import json
import time
from pathlib import Path

import pytest

from agent.subagents import registry, spawn
from gateway import kanban_wake_child_route as wcr
from gateway import kanban_wake_queue as wq
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    CHAT, _card, _claims, _raw_event, _verdict, ah, env as wake_env,
)
from tests.gateway.test_kanban_wake_child_route import _parent
from tests.gateway.test_kanban_wake_housekeeping import _done, _review
from tests.gateway.test_kanban_wake_queue import _crashed, _wake, children, executor  # noqa: F401
from tests.waiting import wait_until

FIELDS = {"event_ts", "claimed_at", "queued_at", "slot_at", "child_started_at", "finished_at", "child_ran", "child_mode",
          "child_route", "fallback", "row", "outcome", "reason"}
PARENT, FABLE = "claude-elr/claude-fable-5-2", "claude-fable-5-2"
FIRST = {"provider": "claude-alr", "model": "claude-opus-5-5", "label": "opus", "source": "global"}
SECOND = {"provider": "claude-dtlr", "model": "claude-opus-5-5", "label": "opus", "source": "fallback"}


def _row(key):
    path = ah.BoomerangWakeState().archive_path
    return [r for r in map(json.loads, path.read_text().splitlines()) if r["key"] == key][-1]


def _ran(goal, action="surface", findings=("own CI red",), **result):
    entry = next(c for c in _claims().values() if c.get("verdict_nonce") and c["verdict_nonce"] in goal)
    return json.dumps({"results": [{"status": "completed", "summary": _verdict(entry, action, findings=list(findings)), "api_calls": 3,
                                    "duration_seconds": 0.0, "model": FABLE, **result}]})


@pytest.fixture
def wakes(request, monkeypatch):
    """``executor`` with the real child runner; ``env["delegate"](**kwargs)`` answers its ``delegate_task`` calls."""
    env = request.getfixturevalue("executor")
    env.update(cap=5, delegate=lambda **kw: _ran(kw["goal"]))
    wq.QUEUE.open()

    async def parent(*_a, **_k):
        return _parent(), "fork"

    monkeypatch.setattr(ah, "parent_resolver", parent)
    monkeypatch.setattr(ah, "run_child", ah._run_child_delegate)
    monkeypatch.setattr(spawn, "delegate_task", lambda **kw: env["delegate"](**kw))
    return env


def _run(env, tid, event_id, row="own_repo_review_human", kind="review_requested"):
    async def go():
        ah._INFLIGHT.clear()   # the tasks of the loop before
        await _wake(env, tid, event_id, row=row, kind=kind, route={"platform": "discord", "chat_id": CHAT})
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    return _row(ah.claim_key(None, tid, event_id))


@pytest.mark.parametrize("action, outcome, reason", [
    ("request_changes", "request_changes", "helper verdict applied: verified"),
    ("surface", "surfaced", "child surfaced it: verified")])
def test_a_wake_its_helper_answered(wakes, action, outcome, reason):
    wakes["delegate"] = lambda **kw: _ran(kw["goal"], action)
    row = _run(wakes, *_review(wakes))
    assert FIELDS <= set(row)
    assert (row["outcome"], row["reason"]) == (outcome, reason)
    assert (row["child_ran"], row["child_mode"], row["child_route"], row["fallback"]) == (True, "fork", PARENT, None)
    assert row["event_ts"] == 0   # what ``_wake`` dispatches with
    assert row["claimed_at"] <= row["queued_at"] <= row["slot_at"] <= row["child_started_at"] <= row["finished_at"]


def test_a_wake_dropped_after_its_wait_ran_no_helper(wakes):
    wakes["cap"], tid = 1, _card(wakes)
    event_id = _crashed(tid)

    async def go():
        await _wake(wakes, wakes["busy"], 1)
        await _wake(wakes, tid, event_id, row="crash_first_occurrence", kind="crashed")
        _done(wakes, tid)
        await wakes["finish"](wakes["busy"])

    asyncio.run(go())
    row = _row(ah.claim_key(None, tid, event_id))
    assert FIELDS <= set(row)
    assert (row["outcome"], row["reason"]) == ("dropped", "the card is done")
    assert row["queued_at"] < row["slot_at"] <= row["finished_at"]
    assert [row[f] for f in ("child_ran", "child_started_at", "child_mode", "child_route", "fallback")] == [
        False, None, None, None, None]


def test_a_merged_wake_names_why_and_never_had_a_slot(wakes):
    wakes["cap"], tid = 1, _card(wakes)
    first, second = _crashed(tid), _crashed(tid)

    async def go():
        await _wake(wakes, wakes["busy"], 1)
        for event_id in (first, second):
            await _wake(wakes, tid, event_id, row="crash_first_occurrence", kind="crashed")

    asyncio.run(go())
    row = _row(ah.claim_key(None, tid, first))
    assert FIELDS <= set(row)
    assert (row["outcome"], row["slot_at"], row["child_ran"]) == ("merged", None, False)
    assert row["queued_at"] and row["reason"]


def test_a_reminder_its_first_helper_answered_has_a_full_row(wakes):
    tid, event_id = _review(wakes)
    _run(wakes, tid, event_id)
    wakes["monkeypatch"].setattr(ah, "review_episode_answered", lambda *_a: True)
    row = _run(wakes, tid, _raw_event(tid, "review_deadman", {}), row="review_deadman", kind="review_deadman")
    assert FIELDS <= set(row)
    assert (row["outcome"], row["child_ran"], row["event_ts"]) == ("episode_answered", False, 0) and row["reason"]


@pytest.mark.parametrize("first, ran_first", [
    ({"error": "lane down"}, False),
    ({"results": [{"status": "failed", "error": "quota", "api_calls": 2, "model": "claude-opus-5-5",
                   "duration_seconds": 60.0}]}, True)])
def test_the_row_names_the_route_that_ran_and_the_ones_tried(wakes, first, ran_first):
    wakes["monkeypatch"].setattr(ah, "_wake_route", lambda *_a: {**FIRST, "chain": [dict(SECOND)]})
    started = []

    def delegate(**kw):
        if kw["provider"] == FIRST["provider"]:
            started.append(time.time())
            return json.dumps(first)
        return _ran(kw["goal"], model=kw["model"])

    wakes["delegate"] = delegate
    row = _run(wakes, *_review(wakes))
    assert (row["child_ran"], row["child_mode"], row["child_route"]) == (True, "fresh", wcr.route_name(SECOND))
    assert row["fallback"] == [wcr.route_name(FIRST), wcr.route_name(SECOND)]
    assert (row["child_started_at"] <= started[0]) is ran_first   # the first helper that ran


def test_a_helper_that_switched_its_own_model_is_named_by_the_one_it_ended_on(wakes):
    wakes["delegate"] = lambda **kw: _ran(kw["goal"], model="gpt-6", route={
        "provider": "cpa", "model": "gpt-6", "fallback_activated": True, "fallback_reason": "quota"})
    row = _run(wakes, *_review(wakes))
    assert (row["child_route"], row["fallback"]) == ("cpa/gpt-6", [PARENT, "cpa/gpt-6"])


@pytest.mark.parametrize("first, route, ran", [
    ({"results": [{"status": "failed", "error": "quota", "api_calls": 2, "model": "claude-opus-5-5"}]}, wcr.route_name(FIRST), True),
    ({"error": "lane down"}, None, False)])
@pytest.mark.parametrize("second", [{"error": "lane down"}, {"results": [{"status": "failed", "error": "no key", "api_calls": 0}]}])
def test_a_route_that_never_started_is_among_the_ones_tried(wakes, first, second, route, ran):
    wakes["monkeypatch"].setattr(ah, "_wake_route", lambda *_a: {**FIRST, "chain": [dict(SECOND)]})
    wakes["delegate"] = lambda **kw: json.dumps(
        {FIRST["provider"]: first, SECOND["provider"]: second}.get(kw.get("provider"), {"error": "parent down"}))
    row = _run(wakes, *_review(wakes))
    assert row["fallback"][:2] == [wcr.route_name(FIRST), wcr.route_name(SECOND)]
    assert (row["child_ran"], row["child_route"]) == (ran, route)


def test_a_blocked_wake_with_its_budget_spent_never_stood_in_line(wakes):
    """It goes straight to the owner past the queue, also when a slot was free as it was claimed."""
    tid, state = _card(wakes), ah.BoomerangWakeState()
    state.claim("spent", {"key": "spent", "task_id": tid, "event_id": 1, "row": "blocked_assess", "claimed_at": time.time(),
                          "state": ah.STATE_TERMINAL, "outcome": "retry", "reason": "resolved"})
    row = _run(wakes, tid, _raw_event(tid, "blocked", {}), row="blocked_assess", kind="blocked")
    assert row["blocked_budget_exhausted"] and row["reason"].startswith("blocked assessment budget exhausted")
    assert (row["queued_at"], row["slot_at"], row["child_ran"]) == (None, None, False)


def test_a_rerun_on_the_planned_route_is_listed_after_the_one_the_first_helper_ended_on():
    run = wq.ChildRun()
    run.trying("claude-alr/opus", "fork")
    run.ended({"status": "failed", "api_calls": 1, "route": {"provider": "cpa", "model": "gpt-6", "fallback_activated": True}})
    run.trying("claude-alr/opus", "fork")
    run.ended({"status": "completed", "api_calls": 1, "model": "claude-opus-5-5"})
    assert run.fields["fallback"] == ["claude-alr/claude-opus-5-5", "cpa/gpt-6", "claude-alr/claude-opus-5-5"]
    assert run.fields["child_route"] == "claude-alr/claude-opus-5-5"


def test_a_rerun_on_the_same_route_is_no_fallback():
    run = wq.ChildRun()
    for status in ("interrupted", "completed"):
        run.trying("claude-alr/opus", "fork")
        run.ended({"status": status, "api_calls": 1, "model": "claude-opus-5-5"})
    assert "fallback" not in run.fields


def test_a_refused_fork_ran_no_helper(wakes):
    from tools import delegate_tool_fork as fork

    def refused(**kw):
        try:
            fork.refuse_live_parent_fork(kw["parent_agent"], "fork_enabled")
        except ValueError as exc:
            return json.dumps({"error": str(exc)})

    wakes["delegate"] = refused
    row = _run(wakes, *_review(wakes))
    assert (row["outcome"], row["child_ran"], row["child_mode"], row["child_route"]) == ("failed", False, None, None)
    assert row["reason"].startswith("no fork (fork_enabled)")


def test_a_helper_a_restart_cut_is_on_the_row_of_its_claim(wakes):
    """The gateway dies while the helper runs: only what was on disk by then can say that it ran."""
    tid, event_id = _review(wakes)
    key, seen = ah.claim_key(None, tid, event_id), {}

    def delegate(**kw):
        child = type("Child", (), {"session_id": "child-1"})()
        registry._register_subagent({"subagent_id": "sa-1", "goal": kw["goal"], "agent": child, "status": "queued",
                                     "started_at": 1234.5})
        try:
            wait_until(lambda: _claims()[key].get("child_session"))
            assert "child_started_at" not in _claims()[key]   # it waits: it has not run
            with registry._active_subagents_lock:
                registry._active_subagents["sa-1"]["status"] = "running"
            wait_until(lambda: _claims()[key].get("child_started_at"))
            seen.update(_claims()[key])
        finally:
            registry._unregister_subagent("sa-1")
        return _ran(kw["goal"])

    wakes["delegate"] = delegate
    row = _run(wakes, tid, event_id)
    assert (seen["child_started_at"], seen["child_mode"], seen["child_route"]) == (1234.5, "fork", PARENT)
    assert row["child_started_at"] == 1234.5


def test_a_queued_helper_is_written_once_and_its_start_once_it_runs(wakes):
    """Each write rewrites the whole state file, and a helper can wait for minutes."""
    tid, event_id = _review(wakes)
    polls, writes, at_start = [], [], []
    find, update = ah.find_live_child, ah.BoomerangWakeState.update_claim
    wakes["monkeypatch"].setattr(ah, "find_live_child", lambda did: polls.append(did) or find(did))
    wakes["monkeypatch"].setattr(ah.BoomerangWakeState, "update_claim", lambda self, key, **fields: (
        writes.append(fields) if "child_session" in fields else None, update(self, key, **fields))[1])

    def delegate(**kw):
        record = {"subagent_id": "sa-1", "goal": kw["goal"], "agent": type("Child", (), {"session_id": "child-1"})()}
        registry._register_subagent({**record, "status": "queued", "started_at": 1000.0})
        try:
            wait_until(lambda: writes)
            seen = len(polls)
            wait_until(lambda: len(polls) >= seen + 4)
            at_start.append(len(writes))
            registry._register_subagent({**record, "status": "running", "started_at": 1234.5})
            wait_until(lambda: any("child_started_at" in w for w in writes))
        finally:
            registry._unregister_subagent("sa-1")
        return _ran(kw["goal"])

    wakes["delegate"] = delegate
    assert _run(wakes, tid, event_id)["child_started_at"] == 1234.5
    assert (at_start, len(writes)) == ([1], 2)


def test_a_start_the_watcher_missed_leaves_out_the_wait_in_the_delegate_queue(wakes):
    left_queue = []

    def delegate(**kw):
        asked = time.time()
        wait_until(lambda: time.time() > asked + 0.2)   # the wait in the delegate queue
        left_queue.append(time.time())
        return _ran(kw["goal"])

    wakes["delegate"] = delegate
    row = _run(wakes, *_review(wakes))
    assert left_queue[0] <= row["child_started_at"] <= row["finished_at"]


def test_a_start_nobody_knows_is_null_and_the_helper_still_ran(wakes):
    wakes["delegate"] = lambda **kw: _ran(kw["goal"], duration_seconds=None)
    row = _run(wakes, *_review(wakes))
    assert (row["child_ran"], row["child_started_at"], row["child_route"]) == (True, None, PARENT)


def test_a_row_closed_without_a_reason_says_so_and_warns(wakes, caplog):
    tid, state = _card(wakes), ah.BoomerangWakeState()
    key = ah.claim_key(None, tid, 7)
    state.claim(key, {"key": key, "task_id": tid, "event_id": 7, "state": ah.STATE_CLAIMED, "claimed_at": 1.0})
    state.update_claim(key, state=ah.STATE_TERMINAL, outcome="surfaced", reason=" ")
    assert _row(key)["reason"] == wq.NO_REASON
    assert "closed without a reason" in caplog.text


def _closes(tree):
    """``(line, names a reason)`` of every place in ``tree`` that writes a claim's terminal state."""
    def terminal(node):
        return getattr(node, "attr", getattr(node, "id", None)) == "STATE_TERMINAL"

    def named(value):
        return not (isinstance(value, ast.Constant) and not value.value)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            pairs = [(k.arg, k.value) for k in node.keywords]
        elif isinstance(node, ast.Dict):
            pairs = [(getattr(k, "value", None), v) for k, v in zip(node.keys, node.values)]
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Subscript):
            pairs = [(getattr(node.targets[0].slice, "value", None), node.value)]
        else:
            continue
        if any(name == "state" and terminal(value) for name, value in pairs):
            yield node.lineno, any(name == "reason" and named(value) for name, value in pairs)


def test_every_place_that_closes_a_claim_names_a_reason():
    """The card's own rule, so the source is what is read: a path no test runs must not close a row without a why."""
    files = sorted(Path(ah.__file__).parent.glob("*.py"))
    found = [(f"{path.name}:{line}", named) for path in files if "STATE_TERMINAL" in (text := path.read_text("utf-8"))
             for line, named in _closes(ast.parse(text))]
    assert len(found) > 15   # the walk still sees the closes
    assert [where for where, named in found if not named] == []


def test_the_walk_sees_each_shape_of_a_close():
    source = ("s.update_claim(k, state=STATE_TERMINAL)\ns.update_claim(k, state=ah.STATE_TERMINAL, reason='')\n"
              "e = {'state': STATE_TERMINAL}\ne['state'] = STATE_TERMINAL\ns.update_claim(k, state=STATE_TERMINAL, reason=why)\n"
              "s.update_claim(k, unless_state=(STATE_TERMINAL,))\n")
    assert sorted(_closes(ast.parse(source))) == [(1, False), (2, False), (3, False), (4, False), (5, True)]
