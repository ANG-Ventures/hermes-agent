"""A review card approved at its PR head with a land in flight is TERMINAL-PENDING (t_26ebe71a).

2026-10-13 07:00-08:30: seven review cards with an APPROVE at the current head and a land queued had their
15-min operator review claim expire while the reviewer waited on CI. The TTL sweep reclaimed each one, scored
it as a worker failure (``gave_up``: failures 2-3 vs effective_limit 2, ``retry_status=review``) and the owner
got ``stuck`` / ``gave_up`` wakes for finished cards. One fixture per rule:

(a) the sweep EXTENDS a terminal-pending review claim instead of reclaiming it;
(b) a review claim that does lapse goes back to ``review`` without touching the retry counter;
(c) the owner wake withholds ``stuck`` on a terminal-pending card with a ``terminal-pending`` receipt.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gateway import kanban_owner_wake as ow
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_terminal_pending as tp
from hermes_cli.kanban_review_schema import REQUIRED_REVIEW_LENSES

HEAD = "3806e0d8a3f043f550f0d5858e89926f5cd5129b"
OTHER = "fad526c44b7ef3a83fc6586f73b3bc1305634196"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir()
    for key in list(os.environ):
        if key.startswith("HERMES_KANBAN"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    return root


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _approve(conn, task_id, head=HEAD, verdict="APPROVE"):
    rec = {"verdict": verdict, "head_sha": head, "reviewer": "human:apollo",
           "lenses": {name: "done" for name in REQUIRED_REVIEW_LENSES}, "findings": 0, "items": [],
           "review_minutes": 5, "batch_id": "n/a: test"}
    kb.add_comment(conn, task_id, "default", "review_coverage: " + json.dumps(rec))


def _operator_review_claim(conn, title="approved, landing", reviewer="human"):
    """The 10-13 shape: ``claim --review`` from a CLI pid that has exited, no worker pid, claim expired."""
    tid = kb.create_task(conn, title=title, assignee="builder")
    impl = kb.claim_task(conn, tid)
    assert impl
    assert kb.request_review(conn, tid, summary="ready", reviewer=reviewer, expected_run_id=impl.current_run_id)
    host = kb._claimer_id().rpartition(":")[0]
    assert kb.claim_review_task(conn, tid, claimer=f"{host}:{_dead_pid()}", operator_claim=True)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET claim_expires = ? WHERE task_id = ? AND ended_at IS NULL", (int(time.time()) - 5, tid))
    return tid


def _land_open(monkeypatch, card: str, head=HEAD):
    """An open land intent for ``card`` at ``head``. No live writer produces one since the retired lander's
    readers were deleted (t_94cefba1), so the tests stand in for :func:`tp.land_intent`."""
    def fake(task_id, at_head):
        if task_id == card and at_head == head:
            return {"source": "test", "id": "01TESTLAND", "repo": "ANG-Ventures/hermes-home", "pr": 4049,
                    "head": head, "state": "pending"}
        return None
    monkeypatch.setattr(tp, "land_intent", fake)


def _kinds(conn, tid):
    return [e.kind for e in kb.list_events(conn, task_id=tid)]


# --- (a) the TTL sweep extends a terminal-pending review claim ---------------------------------------------


def test_sweep_extends_approved_review_claim_with_open_land_request(home, monkeypatch):
    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        _approve(conn, tid)
        _land_open(monkeypatch, tid)
        assert kb.release_stale_claims(conn, failure_limit=1) == 0
        task = kb.get_task(conn, tid)
        assert task.status == "running" and task.claim_expires > time.time()
        ext = [e for e in kb.list_events(conn, task_id=tid) if e.kind == "claim_extended"][-1]
        assert ext.payload["reason"] == "terminal_pending"
        assert ext.payload["land"]["source"] == "test"
        assert "reclaimed" not in _kinds(conn, tid) and "gave_up" not in _kinds(conn, tid)


@pytest.mark.parametrize("shape", ["no-land", "approve-other-head", "newest-is-sendback"])
def test_not_terminal_pending_is_reclaimed_as_before(home, monkeypatch, shape):
    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        _approve(conn, tid, head=OTHER if shape == "approve-other-head" else HEAD)
        if shape == "newest-is-sendback":
            _approve(conn, tid, verdict="CHANGES_REQUESTED")
        if shape != "no-land":
            _land_open(monkeypatch, tid)
        assert tp.terminal_pending(conn, tid) is None
        assert kb.release_stale_claims(conn) == 1
        assert kb.get_task(conn, tid).status == "review"
        assert "reclaimed" in _kinds(conn, tid)


# --- (b) a review-claim reclaim never counts toward the implementation retry budget -------------------------


def test_review_claim_lapse_does_not_count_or_give_up(home):
    with kb.connect() as conn:
        tid = _operator_review_claim(conn, "no land yet")
        for _ in range(3):   # 10-13: three lapses tripped gave_up at failures 2-3 vs limit 2
            assert kb.release_stale_claims(conn, failure_limit=1) == 1
            task = kb.get_task(conn, tid)
            assert task.status == "review"
            assert task.consecutive_failures == 0
            host = kb._claimer_id().rpartition(":")[0]
            assert kb.claim_review_task(conn, tid, claimer=f"{host}:{_dead_pid()}", operator_claim=True)
            with kb.write_txn(conn):
                conn.execute("UPDATE task_runs SET claim_expires = ? WHERE task_id = ? AND ended_at IS NULL", (int(time.time()) - 5, tid))
        assert "gave_up" not in _kinds(conn, tid)


def test_dispatcher_reviewer_run_lapse_still_counts(home, monkeypatch):
    """Prism c54bb0d8dbb3 / 035dc68f1c41: a dispatcher-claimed reviewer run (no ``operator_claim``) whose spawn never
    stamped a pid is a launch failure. Its reclaim counts toward the breaker, is never extended, and its owner
    wake is not withheld as a lease lapse."""
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_TTL_SECONDS", "1")
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="reviewer launch failed", assignee="builder")
        impl = kb.claim_task(conn, tid)
        assert kb.request_review(conn, tid, summary="ready", reviewer="human", expected_run_id=impl.current_run_id)
        _approve(conn, tid)
        _land_open(monkeypatch, tid)          # approved + land open: still not an operator lease, so no extension
        host = kb._claimer_id().rpartition(":")[0]
        assert kb.claim_review_task(conn, tid, claimer=f"{host}:{_dead_pid()}")
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET claim_expires = ? WHERE task_id = ? AND ended_at IS NULL", (int(time.time()) - 5, tid))
            conn.execute("UPDATE task_runs SET started_at = started_at - 100 WHERE task_id = ? AND id = "
                         "(SELECT current_run_id FROM tasks WHERE id = ?)", (tid, tid))
        assert kb.release_stale_claims(conn, failure_limit=1) == 1
        kinds = _kinds(conn, tid)
        assert "claim_extended" not in kinds
        assert "gave_up" in kinds
        rec = [e for e in kb.list_events(conn, task_id=tid) if e.kind == "reclaimed"][-1]
        assert rec.payload.get("dead_claimer_release_basis") != "operator_claim_no_worker"
        assert not ow.is_review_lease_lapse({"kind": "reclaimed", "payload": rec.payload})


def test_implementation_claim_lapse_still_counts(home, monkeypatch):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="impl", assignee="builder")
        assert kb.claim_task(conn, tid)
        from hermes_cli import kanban_db_dispatch as kbd
        kbd._set_worker_pid(conn, tid, 999_998)
        monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET claim_expires = ? WHERE task_id = ? AND ended_at IS NULL", (int(time.time()) - 5, tid))
        assert kb.release_stale_claims(conn, failure_limit=1) == 1
        assert "gave_up" in _kinds(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"


# --- (c) stuck / gave_up owner wakes on a terminal-pending card become a receipt ----------------------------


def _items(conn, tid):
    return [{"event_id": e.id, "kind": e.kind, "trigger": ow.TRIGGER_STUCK, "payload": e.payload,
             "actor_sid": "", "actor_profile": "", "event_ts": e.created_at}
            for e in kb.list_events(conn, task_id=tid) if e.kind in ("gave_up", "reclaimed")]


def _gave_up_card(conn):
    tid = _operator_review_claim(conn)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "gave_up", {"failures": 2, "effective_limit": 2, "retry_status": "review"})
    return tid


def test_owner_wake_withholds_stuck_on_terminal_pending_with_receipt(home, monkeypatch):
    with kb.connect() as conn:
        tid = _gave_up_card(conn)
        _approve(conn, tid)
        _land_open(monkeypatch, tid)
        items = _items(conn, tid)
        other = {"event_id": 1, "kind": "completed", "trigger": ow.TRIGGER_LAST_BLOCKER}
        card = {"board": kb.DEFAULT_BOARD, "task_id": tid}
        kept = ow.terminal_pending_items(kb, card, items + [other], "review")
        assert kept == [other], "only the stuck items are withheld"
        receipts = [e.payload for e in kb.list_events(conn, task_id=tid) if e.kind == "notify_suppressed"]
        assert [(r["kind"], r["reason"], r["path"]) for r in receipts] == [("gave_up", tp.REASON, "owner-wake")]
        from hermes_cli import kanban_show_suppressed as kss
        rows = kss.suppressed_rows(kb.list_events(conn, task_id=tid))
        assert rows and rows[0]["reason"] == "terminal-pending"


def test_owner_wake_withholds_pidless_review_lease_lapse(home):
    """The real 10-13 07:11 payload: a reclaim of an operator review claim, heartbeat_stale from the old run."""
    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        assert kb.release_stale_claims(conn) == 1
        items = _items(conn, tid)
        assert items and items[0]["payload"]["retry_status"] == "review"
        assert items[0]["payload"]["worker_pid"] is None
        assert ow.terminal_pending_items(kb, {"board": kb.DEFAULT_BOARD, "task_id": tid}, items, "review") == []
        receipts = [e.payload for e in kb.list_events(conn, task_id=tid) if e.kind == "notify_suppressed"]
        assert [(r["kind"], r["reason"]) for r in receipts] == [("reclaimed", tp.REASON_LEASE_LAPSE)]


_OP = {"dead_claimer_release_basis": "operator_claim_no_worker"}


@pytest.mark.parametrize("payload", [
    dict(_OP, retry_status="review", worker_pid=4242),       # a spawned reviewer worker died: stuck is real
    dict(_OP, retry_status="ready", worker_pid=None),        # an implementation claim
    dict(_OP, retry_status="review"),                        # no worker_pid field: unknown, fail open
    {"retry_status": "review", "worker_pid": None},          # NULL pid, no operator provenance: a failed launch
    {"retry_status": "review", "worker_pid": None, "dead_claimer_release_basis": "launch_bound"},
])
def test_lease_lapse_is_only_the_operator_review_claim(payload):
    assert not ow.is_review_lease_lapse({"kind": "reclaimed", "payload": dict(payload, heartbeat_stale=True)})
    assert ow.is_review_lease_lapse({"kind": "reclaimed", "payload": dict(_OP, retry_status="review",
                                                                            worker_pid=None)})
    assert not ow.is_review_lease_lapse({"kind": "crashed", "payload": {"retry_status": "review", "worker_pid": None}})


@pytest.mark.parametrize("shape", ["no-land", "not-approved", "card-blocked"])
def test_owner_wake_keeps_stuck_when_not_terminal_pending(home, monkeypatch, shape):
    with kb.connect() as conn:
        tid = _gave_up_card(conn)
        if shape != "not-approved":
            _approve(conn, tid)
        if shape != "no-land":
            _land_open(monkeypatch, tid)
        items = _items(conn, tid)
        status = "blocked" if shape == "card-blocked" else "review"
        assert ow.terminal_pending_items(kb, {"board": kb.DEFAULT_BOARD, "task_id": tid}, items, status) == items
        assert "notify_suppressed" not in _kinds(conn, tid)


# --- Prism round 3 ------------------------------------------------------------------------------------------


def test_extended_workerless_lease_holds_no_worker_slot(home, monkeypatch, all_assignees_spawnable):
    """Prism 5207920d8aa5: an extended terminal-pending lease stays ``running`` (review ownership kept) but the
    board, host and per-profile worker counters do not charge it; a real running worker still counts."""
    from hermes_cli import kanban_db_dispatch as kbd

    with kb.connect() as conn:
        # A worker-profile reviewer: a ready card assigned to the `human` sentinel is parked in todo by the
        # lifecycle entry guard (#126) and never spawns, so it cannot probe the per-profile slot (t_7296326e).
        tid = _operator_review_claim(conn, reviewer="reviewbot")
        assert kb.get_task(conn, tid).assignee == "reviewbot"
        _approve(conn, tid)
        _land_open(monkeypatch, tid)
        assert kb.release_stale_claims(conn) == 0
        assert kb.get_task(conn, tid).status == "running"
        assert kbd.count_running_tasks(conn) == 0
        assert kb._count_running_strict(conn) == 0
        assert kb.count_running_tasks_host() == 0
        # Per-profile cap 1 for the lease's assignee: the ready card of that profile still spawns.
        ready = kb.create_task(conn, title="next", assignee=kb.get_task(conn, tid).assignee)
        spawns: list = []
        res = kbd.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawns.append(task.id) or 42,
                                max_in_progress=1, max_in_progress_per_profile=1)
        assert [t for t, *_ in res.spawned] == [ready]
        assert kb.get_task(conn, tid).status == "running", "the lease keeps the card"
        assert kbd.count_running_tasks(conn) == 1, "a real worker still counts"


def test_unextended_pidless_review_claim_still_counts(home):
    """Only a lease this module positively extended is excluded; an unexpired operator review claim counts."""
    from hermes_cli import kanban_db_dispatch as kbd

    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET claim_expires = ? WHERE task_id = ? AND ended_at IS NULL", (int(time.time()) + 600, tid))
        assert kbd.count_running_tasks(conn) == 1


@pytest.mark.parametrize("kind", ["human", "machine", "default-human"])
def test_operator_sendback_withdraws_the_earlier_approve(home, monkeypatch, kind):
    """Prism 43b2117caf62: an operator send-back writes no coverage record. A human one withdraws the APPROVE until
    a newer APPROVE supersedes it; a machine send-back never holds a landing, so it does not."""
    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        _approve(conn, tid)
        _land_open(monkeypatch, tid)
        assert tp.approve_head(conn, tid) == HEAD
        payload = {"reason": "wrong repo", "operator": "apollo: wrong repo"}
        if kind != "default-human":
            payload["operator_kind"] = kind
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "changes_requested", payload)
        if kind == "machine":
            assert tp.approve_head(conn, tid) == HEAD
            return
        assert tp.approve_head(conn, tid) is None
        assert tp.terminal_pending(conn, tid) is None
        assert kb.release_stale_claims(conn) == 1          # not extended
        time.sleep(1.05)                                   # created_at is whole seconds; a newer APPROVE wins
        _approve(conn, tid)
        assert tp.approve_head(conn, tid) == HEAD


def test_real_request_changes_operator_sendback_withdraws(home, monkeypatch):
    """The same through the real ``request_changes(operator=...)`` path on a card parked in review."""
    from hermes_cli import kanban_identity as _ki

    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.setattr(_ki, "_runs_under_operator_gateway", lambda name: True)
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="approved then bounced", assignee="builder")
        impl = kb.claim_task(conn, tid)
        assert kb.request_review(conn, tid, summary="ready", reviewer="human", expected_run_id=impl.current_run_id)
        _approve(conn, tid)
        _land_open(monkeypatch, tid)
        assert tp.approve_head(conn, tid) == HEAD
        ok, why = kb.request_changes(conn, tid, reason="rebase first", claimer="apollo",
                                     operator="Ace via Apollo: rebase first")
        assert ok, why
        assert tp.approve_head(conn, tid) is None



def test_legacy_land_intent_files_are_not_read(home):
    """t_94cefba1: the retired lander's state dirs may still hold files (the Studio's var/land-requests has
    31,275 entries). With their readers deleted, none of them makes a card terminal-pending."""
    with kb.connect() as conn:
        tid = _operator_review_claim(conn)
        _approve(conn, tid)
        d = home / "var" / "land-requests"
        d.mkdir(parents=True)
        (d / "01LEGACY.json").write_text(json.dumps({"ulid": "01LEGACY", "repo": "o/r", "pr": 1, "card": tid,
                                                     "review_head_sha": HEAD, "created_at": time.time()}))
        q = home / "state" / "apollo-land-queue"
        q.mkdir(parents=True)
        (q / "q.json").write_text(json.dumps({"id": "q", "card": tid, "status": "pending", "merging_sha": HEAD,
                                              "enqueued_at": time.time()}))
        assert tp.land_intent(tid, HEAD) is None
        assert tp.terminal_pending(conn, tid) is None
        assert kb.release_stale_claims(conn) == 1
