"""A mandatory row that cannot be written for one card costs that card its step and nobody else's: each pass of the
dispatcher that reaches a writer of ``records.prs``, ``reviews`` or ``decisions`` goes on with the next card."""
from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_dispatch_from_rows import _host
from tests.hermes_cli.test_kanban_records_mandatory import _card
from hermes_cli import kanban_continuation as continuation
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_schedule as schedule
from hermes_cli import kanban_dispatcher_gone as gone
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_loop_stub as loop_stub
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_placement_block as placement_block
from hermes_cli import kanban_priority_door as door
from hermes_cli import kanban_records_reviews as krv
from hermes_cli import kanban_unknown_pin as unknown_pin
from hermes_cli import kanban_worker_pool as pool


@pytest.fixture
def conn(tmp_path, monkeypatch):
    rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(op, "query_pr_state", lambda repo, number: {"state": "OPEN"})
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: {"terminated": True, "host_local": True})
    monkeypatch.setattr(kb, "_cohort_death_ids", lambda *a, **kw: set())
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _cards(conn, prepare):
    """Two cards in review, the one that will be refused first."""
    cards = [_card(conn, f"ang-ventures/hermes-home#{n}", reviewer="reviewer") for n in (11, 12)]
    for tid in cards:
        prepare(conn, tid)
    return cards


def _forget_the_hand_off(conn, tid):
    """Pruned: the way back to review then writes a new one, and with it a row."""
    conn.execute("DELETE FROM task_events WHERE task_id = ? AND kind = 'review_requested'", (tid,))


def _builder_died(conn, tid, **columns):
    _ready(conn, tid)
    _died(conn, tid, kb.claim_task(conn, tid, claimer=kb._host_prefix() + "1"), columns)


def _reviewer_died(conn, tid, **columns):
    _died(conn, tid, kb.claim_review_task(conn, tid, claimer=kb._host_prefix() + "1"), columns)
    _forget_the_hand_off(conn, tid)


def _died(conn, tid, task, columns):
    """Its worker ran on this host and is dead; ``columns`` say which pass finds that."""
    assert task is not None
    old = int(time.time()) - 7200
    columns = {"worker_pid": _dead_pid(), "started_at": old, **columns}
    conn.execute(f"UPDATE tasks SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ?", (*columns.values(), tid))
    conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))


def _stalled(conn, tid, before=0):
    _reviewer_died(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    now = int(time.time())
    conn.execute("UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?", (now, tid))
    kb._append_event(conn, tid, "heartbeat", {"progress_at": now - 7200}, run_id=run)
    kb._append_event(conn, tid, "stalled", {}, run_id=run)
    for _ in range(before):
        conn.execute("INSERT INTO task_runs(task_id,status,outcome,started_at,ended_at) VALUES(?,'stalled','stalled',1,2)", (tid,))


def _waits_for_parent(conn, tid):
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert kb.block_task(conn, tid, kind="dependency", reason="wait")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))


def _due(conn, tid):
    assert kb.block_task(conn, tid, kind="deferred", reason="later", until=int(time.time()) + 3600)
    conn.execute("UPDATE tasks SET next_eligible_at = 1 WHERE id = ?", (tid,))


def _host_trouble(conn, tid):
    assert kb.block_task(conn, tid, kind="transient", reason="host process gate: fork failed, EAGAIN")
    conn.execute("UPDATE task_events SET created_at = 1 WHERE task_id = ? AND kind = 'blocked'", (tid,))


def _host_lost(conn, tid):
    _reviewer_died(conn, tid)
    kb.merge_run_metadata(conn, kb.get_task(conn, tid).current_run_id, {"origin_probe_failures": 2})
    conn.execute("UPDATE task_runs SET host = 'a-box' WHERE task_id = ? AND ended_at IS NULL", (tid,))


def _loop_refused(conn, tid):
    _reviewer_died(conn, tid)
    kb._append_event(conn, tid, loop_stub.REFUSED, {"host": "a-box", "rc": 1}, run_id=kb.get_task(conn, tid).current_run_id)


def _dispatcher_gone(conn, tid):
    """Only a tick's claim of a ready card carries the mark that says whose claim it is."""
    _ready(conn, tid)
    pid = _dead_pid()
    extra = {gone.MARK: {"pid": pid, "fingerprint": "boot|1", "ancestors": []}}
    assert kb.claim_task(conn, tid, claimer=f"{kb._host_prefix()}{pid}", event_extra=extra)


def _ready(conn, tid):
    assert kb.request_sendback(conn, tid, payload={"source": "ci-red", "reason": "red", "summary": "s"})[0]


def _refuse_workspaces(conn, cards):
    for tid in cards:
        assert kb._release_claim_for_workspace_refusal(conn, tid, kbd.DispatchResult(), "no mount")


def _park_unknown(conn, cards):
    return unknown_pin.park_unknown_pins(conn, dict.fromkeys(cards, "no-such-host"))


def _skills(conn, cards):
    for tid in cards:
        kb._card_skills_refused(conn, tid, "default", kbd.DispatchResult(), dry_run=False)


def _starts(why):
    def run(conn, cards):
        def spawn(task, workspace, **kw):
            raise why
        kbd.dispatch_once(conn, spawn_fn=spawn, failure_limit=1)
    return run


def _hosts():
    serve = ("worker", "reviewer")
    return pool.PoolConfig(hosts=("ci-a", "ci-b"), profiles=serve,
                           pool_hosts=tuple(replace(_host(name), profiles=serve) for name in ("ci-a", "ci-b")))


def _misplaced(conn, tid):
    """Its reviewer blocked it: it needs another host than the one it ran on."""
    run = kb.claim_review_task(conn, tid).current_run_id
    kb._append_event(conn, tid, "worker_allocated", {"host": "ci-a", "reason": "band_spilling"}, run_id=run)
    kb._append_event(conn, tid, "spawned", {"pid": 1}, run_id=run)
    conn.execute("UPDATE task_runs SET host = 'ci-a' WHERE id = ?", (run,))
    assert kb.block_task(conn, tid, kind="capability", reason="needs host: ci-b")


def _reroute(conn, cards):
    placement_block.reroute_placement_blocks(conn, _hosts())


def _reimaged(conn, tid):
    _ready(conn, tid)
    conn.execute("UPDATE tasks SET origin_host = 'ci-a', workspace_path = '/ws' WHERE id = ?", (tid,))


def _route_to_origin(conn, cards):
    for tid in cards:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        continuation.origin_route(conn, row, _hosts(), config={"placement": {"continuation": "enforce"}},
                                  states={("ci-a", "/ws"): "host_key_mismatch"})


def _loop_asked_about(conn, tid):
    """Its last run is not proven dead, and the card is blocked with that question."""
    run = kb.claim_review_task(conn, tid).current_run_id
    kb._append_event(conn, tid, loop_stub.SENT, {"host": "ci-a", "fence": "f"}, run_id=run)
    assert kb.block_task(conn, tid, kind="needs_input", reason=f"{loop_host._question(run)}ci-a")


def _settle(conn, cards):
    """Nobody has reached the host for long enough."""
    board = conn.execute("PRAGMA database_list").fetchone()[2]
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(loop_host, "_stub_dead_for", lambda *a: loop_host.UNREACHED_SECONDS + 1)
        patched.setattr(loop_host, "_asking", {(board, run["id"]): loop_host._Ask(silent_since=-1e9)
                                               for run in loop_host._unsettled(conn, since=0)})
        loop_host.settle_stops(conn, lambda *a: None)


PASSES = {
    "dead worker": (_reviewer_died, lambda c, cards: kbd.detect_crashed_workers(c), "review"),
    "expired claim": (lambda c, t: _reviewer_died(c, t, claim_expires=1), lambda c, cards: kb.release_stale_claims(c), "review"),
    "expired claim of a builder": (lambda c, t: _builder_died(c, t, claim_expires=1), lambda c, cards: kb.release_stale_claims(c), "ready"),
    "silent worker": (_reviewer_died, lambda c, cards: kbd.detect_stale_running(c, stale_timeout_seconds=1), "review"),
    "runtime limit": (lambda c, t: _reviewer_died(c, t, max_runtime_seconds=1), lambda c, cards: kbd.enforce_max_runtime(c), "review"),
    "stalled worker": (_stalled, lambda c, cards: kb.detect_progress_stalls(c), "review"),
    "stalled worker, third time": (lambda c, t: _stalled(c, t, 2), lambda c, cards: kb.detect_progress_stalls(c), "blocked"),
    "orphaned running card": (lambda c, t: _reviewer_died(c, t, claim_lock=None), lambda c, cards: kbd.reconcile_orphaned_running(c), "ready"),
    "gone dispatcher": (_dispatcher_gone, lambda c, cards: gone.recover(c), "ready"),
    "lost pool host": (_host_lost, lambda c, cards: continuation.interrupt_lost_hosts(c, {}), "review"),
    "refused loop": (_loop_refused, lambda c, cards: loop_host.requeue_refused(c), "review"),
    "workspace refusal": (_reviewer_died, _refuse_workspaces, "review"),
    "promotion": (_waits_for_parent, lambda c, cards: kb.recompute_ready(c), "review"),
    "timed wake": (_due, lambda c, cards: schedule.wake_due_scheduled(c), "review"),
    "host recovered": (_host_trouble, lambda c, cards: kb.requeue_host_transient_blocks(c, note="ok"), "review"),
    "unknown host pin": (_ready, _park_unknown, "blocked"),
    "missing skill": (lambda c, t: (_ready(c, t), c.execute("UPDATE tasks SET skills = '[\"no-such\"]' WHERE id = ?", (t,))), _skills, "blocked"),
    "failed start": (_ready, _starts(RuntimeError("no start")), "blocked"),
    "held start": (_ready, _starts(door.DoorFault("auth", "no token")), "blocked"),
    "placement re-route": (_misplaced, _reroute, "review"),
    "lost origin host": (_reimaged, _route_to_origin, "blocked"),
    "ended loop": (_loop_asked_about, _settle, "review"),
}


def _refuse(monkeypatch, tid, name="_seen"):
    real = getattr(krv, name)

    def refused(conn, task_id, *args, **kw):
        if task_id == tid:
            raise sqlite3.OperationalError("boom")
        return real(conn, task_id, *args, **kw)
    monkeypatch.setattr(krv, name, refused)


def _state(conn, tid):
    """The card and its review. A failed start leaves the claim and its event, so those are left out there."""
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} WHERE {'id' if t == 'tasks' else 'task_id'} = ?", (tid,))]
            for t in ("tasks", "task_runs", "task_events", "review_cycles", "review_assignments", "pr_verdicts")}


@pytest.mark.parametrize("name", PASSES)
def test_a_refused_row_of_one_card_does_not_stop_the_pass(conn, monkeypatch, caplog, name):
    prepare, run, then = PASSES[name]
    monkeypatch.setattr(unknown_pin, "refusal_line", lambda *a: "unknown host")
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    bad, good = _cards(conn, prepare)
    before, lines = _state(conn, bad), len(list(journal.read_entries(None)))
    with monkeypatch.context() as broken:
        _refuse(broken, bad)
        with caplog.at_level(logging.ERROR, logger=kr.__name__):
            run(conn, [bad, good])
    assert not conn.in_transaction
    assert kb.get_task(conn, good).status == then
    assert [r for r in caplog.records if r.name == kr.__name__ and bad in r.getMessage() and "boom" in r.getMessage()]
    assert not [r for r in caplog.records if r.name == kr.__name__ and good in r.getMessage()]
    after = _state(conn, bad)
    if name in ("failed start", "held start"):   # the claim came first, in a transaction of its own: it stays for the sweeps
        assert kb.get_task(conn, bad).status == "running" and after["review_cycles"] == before["review_cycles"]
    else:
        if name == "lost pool host":   # how often the host did not answer is counted before, on its own
            del before["task_runs"], after["task_runs"]
            monkeypatch.setattr(time, "time", lambda now=time.time() + 60: now)   # it asks a host once in 45 s
        if name == "runtime limit":   # so that the sweep for dead workers leaves the run to the next runtime pass
            assert after["task_events"].pop()[3] == "timeout_pending"
        assert after == before
        assert not [e for e in list(journal.read_entries(None))[lines:] if e.get("task_id") == bad and e["kind"] != "timeout_pending"]
        run(conn, [bad, good])   # the next tick, with the record repaired
        assert kb.get_task(conn, bad).status == then


@pytest.mark.parametrize("crash", ["dead worker", "expired claim", "runtime limit"])
def test_a_refused_breaker_of_one_card_does_not_stop_the_pass(conn, monkeypatch, caplog, crash):
    """The run is ended and the card is back in review; then its failure is counted and the breaker trips."""
    prepare, run, _ = PASSES[crash]
    monkeypatch.setattr(kbd, "DEFAULT_FAILURE_LIMIT", 1)
    bad, good = _cards(conn, prepare)
    _refuse(monkeypatch, bad, "_close")
    run(conn, [bad, good])
    assert kb.get_task(conn, good).status == "blocked"
    task = kb.get_task(conn, bad)
    assert (task.status, task.consecutive_failures) == ("review", 0)
    assert bad in caplog.text and "boom" in caplog.text


def test_a_row_of_the_ended_run_that_fails_costs_one_card_its_step(conn, monkeypatch):
    """The refusal comes after the status write. The lines and marks of the card go too; those of the cards before it stay."""
    first, bad, good = cards = [*_cards(conn, _reviewer_died), _card(conn, "ang-ventures/hermes-home#13", reviewer="reviewer")]
    _reviewer_died(conn, good)
    before, lines, real = _state(conn, bad), len(list(journal.read_entries(None))), kb._end_run

    def ended(c, task_id, **kw):
        run = real(c, task_id, **kw)
        kb._journal_append(c, task_id, "probe", {})
        kr.write(c, "prs", lambda: c.execute("INSERT INTO no_such_table VALUES (1)") if task_id == bad else None)
        return run
    monkeypatch.setattr(kb, "_end_run", ended)
    kbd.detect_crashed_workers(conn)
    assert [kb.get_task(conn, tid).status for tid in cards] == ["review", "running", "review"]
    assert _state(conn, bad) == before
    assert {e["task_id"] for e in list(journal.read_entries(None))[lines:] if e["kind"] == "probe"} == {first, good}


def test_a_tick_handles_the_card_after_the_refused_one(conn, monkeypatch, caplog):
    bad, good = _cards(conn, _reviewer_died)
    _refuse(monkeypatch, bad)
    for _ in range(2):   # and the next one does
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **kw: None, max_spawn=0)
    assert result is not None
    assert (kb.get_task(conn, bad).status, kb.get_task(conn, good).status) == ("running", "review")
    assert bad in caplog.text


def test_a_failure_that_is_no_record_is_the_pass_s_own(conn, monkeypatch):
    _cards(conn, _reviewer_died)
    monkeypatch.setattr(kb, "_end_run", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        kbd.detect_crashed_workers(conn)
