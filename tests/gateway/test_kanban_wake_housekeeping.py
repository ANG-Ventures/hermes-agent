"""Only a real change of the card discards a wake child's answer, and a stale reminder says why (t_18dd13a8).

Real temp board, queue, ``run_entry`` and executor; the parent and the child are the seams.
"""
from __future__ import annotations

import asyncio

import pytest

from gateway import kanban_wake_queue as wq
from hermes_cli import kanban_db as kb
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    WORKER_SID, _card, _claims, _green, _human_handback, _raw_event, _verdict, ah, env as wake_env,
)
from tests.gateway.test_kanban_wake_queue import _wake, children, executor  # noqa: F401

# Spelled out: a kind added to the list needs its own case here.
_HOUSEKEEPING = [
    "heartbeat", "claim_extended", "loop_host_ended", "orphans_reaped", "worker_leftovers_reaped",
    "continuation_observed", "placement_affinity_warn", "retention_shadow", "allocation_wait",
    "dispatch_scope_partial", "dispatch_scope_unknown", "dispatch_collision_warning", "attachment_read",
    "notify_suppressed", "loop_host_transcript_owed", "loop_host_transcript_tried",
    "loop_host_transcript"]


def _event(tid, kind, payload=None, session=None):
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[session] if session else [], profile="worker", surface="worker"), \
            kb.write_txn(conn):
        kb._append_event(conn, tid, kind, payload or {})


def _owner_comment(env, tid):
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[env["group"].session_id], profile="default", surface="gateway"):
        kb.add_comment(conn, tid, "default", "I read it myself")


def _send_back(_env, tid):
    with kb.connect_closing() as conn, kb.mutation_actor(session_ids=[], profile="default", surface="gateway"):
        ok, detail = kb.request_changes(conn, tid, reason="CI red", claimer="ci-sendback", operator="ci-sendback: CI red",
                                        operator_kind=kb.OPERATOR_KIND_MACHINE)
    assert ok, detail


def _done(_env, tid):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))


@pytest.fixture
def wakes(request, monkeypatch):
    """``executor`` with free slots, so no wake waits. ``during`` runs while the child runs."""
    env = request.getfixturevalue("executor")
    env.update(cap=5, during=lambda: None)
    wq.QUEUE.open()

    async def parent(*_a, **_k):
        return object(), "fork"

    def child(_parent, goal, _mode):
        env["during"]()
        entry = next(c for c in _claims().values() if c.get("verdict_nonce") and c["verdict_nonce"] in goal)
        return "completed", _verdict(entry, env["action"], findings=["own CI red"])

    monkeypatch.setattr(ah, "parent_resolver", parent)
    monkeypatch.setattr(ah, "run_child", child)
    return env


def _review(env, pr=3401):
    _green(env, pr)
    tid = _card(env)
    _human_handback(tid, pr)
    with kb.connect_closing() as conn:
        return tid, max(e.id for e in kb.list_events(conn, tid) if e.kind == "review_requested")


def _run(env, tid, event_id, row, kind):
    async def go():
        await _wake(env, tid, event_id, row=row, kind=kind, text="text")
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    return _claims()[ah.claim_key(None, tid, event_id)]


@pytest.mark.parametrize("session", [None, WORKER_SID])
@pytest.mark.parametrize("kind", _HOUSEKEEPING)
def test_a_housekeeping_event_does_not_discard_the_answer(wakes, kind, session):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["during"] = "request_changes", lambda: _event(tid, kind, session=session)
    assert _run(wakes, tid, event_id, "own_repo_review_human", "review_requested")["outcome"] == "request_changes"


@pytest.mark.parametrize("change", [_done, _send_back, _owner_comment])
def test_a_real_change_beside_housekeeping_still_discards_it(wakes, change):
    tid, event_id = _review(wakes)

    def during():
        _event(tid, "heartbeat", session=WORKER_SID)
        change(wakes, tid)
        _event(tid, "loop_host_ended", session=WORKER_SID)

    wakes["action"], wakes["during"] = "request_changes", during
    claim = _run(wakes, tid, event_id, "own_repo_review_human", "review_requested")
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved")


@pytest.mark.parametrize("author, outcome, reason, turns", [
    ("human:apollo", "stale", "operator already acted", 0),
    ("worker", "surfaced", "child surfaced it: verified", 1)])   # a worker's comment is not the owner acting
def test_a_reminder_the_owner_answered_says_why_it_ended(wakes, author, outcome, reason, turns):
    tid, _event_id = _review(wakes)
    event_id = _raw_event(tid, "review_deadman", {})
    session = WORKER_SID if author == "worker" else None
    wakes["action"], wakes["during"] = "surface", lambda: _event(tid, "commented", {"author": author}, session)
    claim = _run(wakes, tid, event_id, "review_deadman", "review_deadman")
    assert (claim["outcome"], claim.get("reason"), len(wakes["adapter"].handled)) == (outcome, reason, turns)
