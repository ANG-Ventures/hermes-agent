"""``review_steps``: what each event did to a card's review, kept by the board file and read instead of the events."""
from __future__ import annotations

import contextlib
import json
import random
import sqlite3
import sys

import pytest

from gateway import kanban_boomerang_wake as wake
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_db_init import _make_legacy_db, _setup_home
from tests.hermes_cli.test_kanban_records_prs import _cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_records_reviews as krv
from hermes_cli import kanban_records_schema as krs
from hermes_cli import kanban_transfer as transfer
from hermes_cli import record_switch

KINDS = ("review_requested", "assigned", "commented", "claimed", "heartbeat", "promoted", *kb._REVIEW_EXIT_KINDS)
PAYLOADS = [None, "{broken", "[1]", "{}", {"status": "review"}, {"status": "ready"}, {"to_status": "review", "assignee": "argus"},
            {"to_status": "ready"}, {"assignee": "a"}, {"assignee": " b "}, {"assignee": "  "}, {"assignee": 3},
            {"source": "lifecycle_entry_repair"}, {"reviewer": "r"}, {"review_exit_id": 0}, {"review_exit_id": 2},
            {"source": "lifecycle_entry_repair", "review_exit_id": 1}, {"source": "lifecycle_entry_repair", "review_exit_id": 3}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _mode(home, mode):
    rec.switch(home, reviews=mode)
    record_switch.mode("reviews", fresh=True)


def _event(conn, tid, kind, payload):
    said = json.dumps(payload) if isinstance(payload, dict) else payload
    return conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, 1)", (tid, kind, said)).lastrowid


def _compare(conn, tid, events):
    for before in (*events, events[-1] + 1, sys.maxsize):
        assert krv.cycle_steps(conn, tid, before) == kb._event_cycle_scan(conn, tid, before), before
        for stamp in ((events[0], inside, back) for inside in (True, False) for back in (True, False)):
            assert krv.cycle_steps(conn, tid, before, stamp) == kb._event_cycle_scan(conn, tid, before, stamp), (before, stamp)
        assert krv.entered_review(conn, tid, before) == wake._review_entry_id(kb, conn, tid, before)


@pytest.mark.parametrize("seed", range(40))
def test_the_steps_answer_as_the_events_do(conn, seed):
    pick = random.Random(seed)
    tid, events = kb.create_task(conn, title="t"), []
    for role in ("review", "implement"):   # runs that a retry took back into review
        run = conn.execute("INSERT INTO task_runs (task_id, status, role, started_at, ended_at) VALUES (?, 'crashed', ?, 1, 1)",
                           (tid, role)).lastrowid
        for old, new in (("running", "review"), ("review", "running")) if pick.random() < .7 else ():
            conn.execute("INSERT INTO task_status_audit (task_id, old_status, new_status, old_run_id, changed_at) VALUES (?, ?, ?, ?, 1)",
                         (tid, old, new, run))
    for _ in range(25):
        kind = pick.choice(KINDS) if pick.random() < .6 else pick.choice(("review_requested", "assigned", "unblocked", "commented"))
        events.append(_event(conn, tid, kind, pick.choice(PAYLOADS)))
    _compare(conn, tid, events)
    live = [tuple(r)[:-1] for r in conn.execute("SELECT * FROM review_steps ORDER BY event_id")]
    conn.execute("DELETE FROM review_steps")
    kb._krs.fill_review_steps(conn, tid)
    assert [tuple(r)[:-1] for r in conn.execute("SELECT * FROM review_steps ORDER BY event_id")] == live
    _compare(conn, tid, events)


@pytest.mark.parametrize("role, answer", [("review", False), ("implement", True)])
def test_the_retry_of_a_reviewers_run_goes_on_with_the_round(conn, role, answer):
    """The builder named while the card waited stays the operator's choice; another run's return is a new hand-off."""
    tid = kb.create_task(conn, title="t")
    events = [_event(conn, tid, kind, said) for kind, said in (
        ("review_requested", {}), ("blocked", {}), ("assigned", {"assignee": "builder"}), ("unblocked", {"status": "review"}))]
    run = conn.execute("INSERT INTO task_runs (task_id, status, role, started_at, ended_at) VALUES (?, 'crashed', ?, 1, 1)",
                       (tid, role)).lastrowid
    left = conn.execute("SELECT COALESCE(max(id), 0) FROM task_status_audit").fetchone()[0]
    conn.execute("INSERT INTO task_status_audit (task_id, old_status, new_status, old_run_id, changed_at) "
                 "VALUES (?, 'running', 'review', ?, 1)", (tid, run))
    events.append(_event(conn, tid, "review_requested", {"source": "lifecycle_entry_repair", "review_exit_id": left}))
    _compare(conn, tid, events)
    assert krv.cycle_steps(conn, tid, sys.maxsize) == ([], answer)


def test_the_verbs_leave_steps_that_answer_as_their_events_do(conn):
    """Live, not backfilled: after each verb, also with a hand-off event that the verb rewrites."""
    tid = kb.create_task(conn, title="t", assignee="worker")

    def handed(who="human:one"):
        return kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer=who, force=True)

    def raw(status):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        return True
    for act in (handed, lambda: kb.assign_task(conn, tid, "human:two"),
                lambda: kb.block_task(conn, tid, kind="needs_input", reason="wait"), lambda: kb.assign_task(conn, tid, "builder"),
                lambda: kb.add_comment(conn, tid, "worker", "note"), lambda: kb.unblock_task(conn, tid),
                lambda: kb.request_sendback(conn, tid, payload={"source": "ci-red", "reason": "r", "summary": "s"})[0],
                handed, lambda: raw("ready"), lambda: raw("review"), lambda: raw("blocked"), lambda: raw("review"),
                lambda: kb.complete_task(conn, tid, summary="ok", force=True),
                lambda: kb.reopen_task(conn, tid, actor="apollo", to_status="review", reason="again")[0]):
        assert act()
        events = [r[0] for r in conn.execute("SELECT id FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]
        _compare(conn, tid, events)
        live = [tuple(r)[:-1] for r in conn.execute("SELECT * FROM review_steps ORDER BY event_id")]
        with pytest.raises(ZeroDivisionError), kb.write_txn(conn):
            conn.execute("DELETE FROM review_steps")
            kb._krs.fill_review_steps(conn, tid)
            assert [tuple(r)[:-1] for r in conn.execute("SELECT * FROM review_steps ORDER BY event_id")] == live
            raise ZeroDivisionError


def _raw(conn, tid, status, who=None):
    conn.execute("UPDATE tasks SET status = ?, assignee = COALESCE(?, assignee) WHERE id = ?", (status, who, tid))


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_raw_return_to_review_is_with_the_reviewer_it_names(home, conn, mode):
    """The cycle is written inside the insert of the hand-off, before the file's own trigger has run."""
    _mode(home, mode)
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer="human:one", force=True)
    assert kb.assign_task(conn, tid, "human:two")
    _raw(conn, tid, "todo")
    _raw(conn, tid, "review", "human:three")
    assert kb._latest_review_provenance(conn, tid) == "human:three"
    assert [r[0] for r in conn.execute("SELECT reviewer FROM review_cycles WHERE task_id = ?", (tid,))] == ["human:three"]


VERBS = {
    "assign": lambda conn, tid, who: kb.assign_task(conn, tid, who),
    "block": lambda conn, tid, who: kb.block_task(conn, tid, kind="needs_input", reason="wait"),
    "unblock": lambda conn, tid, who: kb.unblock_task(conn, tid),
    "hand": lambda conn, tid, who: kb.request_review(conn, tid, summary="s", reviewer=who, force=True),
    "comment": lambda conn, tid, who: kb.add_comment(conn, tid, "worker", "note"),
    "send back": lambda conn, tid, who: kb.request_sendback(conn, tid, payload={"source": "ci-red", "reason": "r", "summary": "s"}),
    "raw review": lambda conn, tid, who: _raw(conn, tid, "review", who),
    **{f"raw {s}": lambda conn, tid, who, s=s: _raw(conn, tid, s) for s in ("todo", "blocked", "ready")},
}


def _recorded(conn, history):
    """The card's cycles and its reviewer after each move. Events are counted from the card's first."""
    tid, seen = kb.create_task(conn, title="t", assignee="worker"), []
    first = conn.execute("SELECT min(id) FROM task_events WHERE task_id = ?", (tid,)).fetchone()[0]
    for act, who in history:
        with contextlib.suppress(ValueError, RuntimeError):   # a verb that refuses the move
            VERBS[act](conn, tid, who)
        cycles = [(r[0], r[1], r[2] and r[2] - first, r[3] and r[3] - first, r[4]) for r in conn.execute(
            "SELECT implementer, reviewer, open_event, close_event, outcome FROM review_cycles WHERE task_id = ? ORDER BY id", (tid,))]
        seen.append((act, who, kb.get_task(conn, tid).status, kb._latest_review_provenance(conn, tid), cycles))
    return seen


def _history(seed):
    pick = random.Random(seed)
    return [(pick.choice(tuple(VERBS)), f"human:{n}") for n in range(20)]


@pytest.mark.parametrize("history", [
    [("raw review", "human:1"), ("raw todo", ""), ("assign", "human:2"), ("raw review", "human:3")],
    [("raw review", "human:1"), ("assign", "human:2"), ("raw todo", ""), ("raw review", "human:3")],
    [("hand", "human:1"), ("block", ""), ("raw todo", ""), ("assign", "human:2"), ("unblock", ""), ("raw review", "human:3")],
    [("hand", "human:1"), ("block", ""), ("unblock", ""), ("raw todo", ""), ("assign", "human:2"), ("raw review", "human:3")],
    *map(_history, range(40))])
def test_the_stored_cycles_are_those_the_events_give(home, conn, monkeypatch, history):
    """The writers ask the reader in the middle of a statement: compare what they stored, not only what it says later."""
    _mode(home, "on")
    recorded = _recorded(conn, history)
    monkeypatch.setattr(krv, "cycle_steps", kb._event_cycle_scan)
    assert recorded == _recorded(conn, history)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_each_mode_reads_its_own_source(home, conn, caplog, mode):
    _mode(home, mode)
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer="human:one", force=True)
    assert kb.assign_task(conn, tid, "human:two")
    entered = conn.execute("SELECT id FROM task_events WHERE kind = 'review_requested'").fetchone()[0]
    assert kb._review_cycle_scan(conn, tid) == (["human:two"], True)
    assert wake._review_entry_id(kb, conn, tid, sys.maxsize) == entered and "record_mismatch" not in caplog.text
    conn.execute("DELETE FROM task_events" if mode == "on" else "DELETE FROM review_steps")   # pruned; or never filled
    assert kb._review_cycle_scan(conn, tid) == (["human:two"], True)
    assert wake._review_entry_id(kb, conn, tid, sys.maxsize) == entered


def test_a_raw_shell_and_an_older_build_leave_their_steps_too(home, conn):
    tid = kb.create_task(conn, title="t")
    with rec.older_writers(), sqlite3.connect(kb.kanban_db_path()) as raw:
        _event(raw, tid, "review_requested", {"reviewer": "argus"})
    raw.close()
    assert [tuple(r) for r in conn.execute("SELECT kind, phase, source FROM review_steps")] == [("review_requested", "in", "event")]


def test_a_board_with_text_ids_has_its_triggers_back_after_the_migration(tmp_path, monkeypatch):
    """The migration drops the old ``task_events``, and the triggers of a table go with it."""
    path = _setup_home(tmp_path, monkeypatch)
    _make_legacy_db(path)
    with kbc.connect_closing(path) as conn:
        event = _event(conn, "task-1", "review_requested", {})
        conn.execute("UPDATE task_events SET payload = '{\"review_exit_id\": 7}' WHERE id = ?", (event,))
        assert [tuple(r) for r in conn.execute("SELECT event_id, phase, exit_id FROM review_steps")] == [(event, "in", 7)]


def test_a_rebuild_fills_what_is_missing_and_undo_takes_only_that(conn):
    old, new = kb.create_task(conn, title="old"), kb.create_task(conn, title="new")
    _event(conn, old, "review_requested", {"reviewer": "argus"})
    _event(conn, old, "changes_requested", {})
    conn.execute("DELETE FROM review_steps")
    _event(conn, new, "review_requested", {"reviewer": "argus"})
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--check") == 1 and _cli(*base, "--apply") == 0 and _cli(*base, "--check") == 0
    assert conn.execute("SELECT count(*) FROM review_steps WHERE source = 'rebuilt'").fetchone()[0] == 2
    assert _cli(*base, "--undo", "--apply") == 0
    assert [r[0] for r in conn.execute("SELECT task_id FROM review_steps")] == [new]


def test_undo_leaves_a_step_that_a_live_event_has_changed(conn):
    """Its own event may be pruned since: no rebuild would bring the step back."""
    tid = kb.create_task(conn, title="t")
    entered = _event(conn, tid, "review_requested", {"source": "lifecycle_entry_repair"})
    conn.execute("DELETE FROM review_steps")
    krs.fill_review_steps(conn, tid)
    _event(conn, tid, "unblocked", {"status": "review"})
    conn.execute("DELETE FROM task_events WHERE id = ?", (entered,))
    assert _cli("--board", "default", "records", "rebuild", "--undo", "--apply") == 0
    assert conn.execute("SELECT resumed FROM review_steps WHERE event_id = ?", (entered,)).fetchone()[0] == 1


def test_the_steps_go_with_the_card_and_with_a_rollback(conn):
    tid = kb.create_task(conn, title="t")
    with pytest.raises(RuntimeError), kb.write_txn(conn):
        _event(conn, tid, "review_requested", {})
        raise RuntimeError
    assert not conn.execute("SELECT 1 FROM review_steps").fetchone()
    _event(conn, tid, "review_requested", {})
    assert kb.delete_task(conn, tid) and not conn.execute("SELECT 1 FROM review_steps").fetchone()


PARSERS = ("_event_cycle_scan", "_event_resume", "_event_reviewer", "_event_reviewers")


def test_with_the_rows_on_no_verb_parses_the_history(home, conn, monkeypatch):
    """The parsers of old events are for the rebuild and for ``off`` and ``shadow``."""
    for name in PARSERS:
        monkeypatch.setattr(kb, name, lambda *a, _name=name, **kw: pytest.fail(f"{_name} was called"))
    _mode(home, "on")
    tid = kb.create_task(conn, title="t", assignee="worker")

    def handed():
        return kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer="human:one", force=True)
    for act, status in (
            (handed, "review"), (lambda: kb.assign_task(conn, tid, "human:two"), "review"),
            (lambda: kb.block_task(conn, tid, kind="needs_input", reason="wait"), "blocked"),
            (lambda: kb.unblock_task(conn, tid), "review"),
            (lambda: kb.request_sendback(conn, tid, payload={"source": "ci-red", "reason": "r", "summary": "s"})[0], "ready"),
            (handed, "review"),
            (lambda: kb.request_changes(conn, tid, reason="fix", claimer="apollo", operator="Apollo: rework")[0], "ready"),
            (handed, "review"), (lambda: kb.complete_task(conn, tid, summary="ok", force=True), "done"),
            (lambda: kb.reopen_task(conn, tid, actor="apollo", to_status="review", reason="again")[0], "review")):
        assert act() and kb.get_task(conn, tid).status == status
        ran = []
        conn.set_trace_callback(ran.append)
        assert wake._review_entry_id(kb, conn, tid, sys.maxsize)
        conn.set_trace_callback(None)
        assert ran and not [sql for sql in ran if "task_events" in sql]
    _mode(home, "off")
    with pytest.raises(pytest.fail.Exception, match="_event_cycle_scan"):   # the guard would have seen a call
        kb._review_cycle_scan(conn, tid)


def test_an_imported_board_keeps_its_steps_and_gives_no_event_their_ids(home, conn):
    """Retention prunes events, not steps: an import that started the ids again would lose a later step, and an undo of
    a rebuild would take the steps of another board."""
    tid = kb.create_task(conn, title="t", assignee="worker")
    conn.execute("INSERT INTO review_steps VALUES (5000, ?, 'review_requested', 'in', NULL, 0, 0, NULL, 'rebuilt')", (tid,))
    krs.mark_imported(conn, "default", None)
    assert conn.execute("SELECT source FROM review_steps WHERE event_id = 5000").fetchone()[0] == "imported"
    assert _event(conn, tid, "assigned", {"assignee": "a"}) > 5000


def _handed_and_swapped(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer="human:one", force=True)
    assert kb.assign_task(conn, tid, "human:two")
    return tid


def _wake_is_fresh(conn, tid):
    """The freshness guard of a wake: what the board itself wrote about this stay in review is no news."""
    entered, cursor = conn.execute("SELECT max(CASE WHEN kind = 'review_requested' THEN id END), max(id) FROM task_events "
                                   "WHERE task_id = ?", (tid,)).fetchone()
    _event(conn, tid, "review_deadman", {"episode": entered})
    assert wake._review_entry_id(kb, conn, tid, cursor) == entered
    return wake._moved({"task_id": tid, "event_id": cursor, "cursor_event_id": cursor, "child_session": "",
                        "status": kb.get_task(conn, tid).status}, kb, conn) is None


@pytest.mark.parametrize("rebuilt", [False, True])
def test_a_card_from_before_the_steps_keeps_its_cycle_its_reviewer_and_its_wake(home, conn, caplog, rebuilt):
    """The switch is on and the board was not rebuilt: the events answer, and each such read is counted in the log."""
    tid = _handed_and_swapped(conn)
    conn.execute("DELETE FROM review_steps")
    assert not rebuilt or _cli("--board", "default", "records", "rebuild", "--apply") == 0
    _mode(home, "on")
    assert kb._review_cycle_scan(conn, tid) == (["human:two"], True)
    assert kb.add_comment(conn, tid, "worker", "note")   # the writers look at the open cycle, and may not turn its reviewer back
    krv.settle(conn, tid)
    assert kb._latest_review_provenance(conn, tid) == "human:two" and _wake_is_fresh(conn, tid)
    assert {f"field={field}:" in caplog.text for field in ("steps", "entered")} == {not rebuilt}


@pytest.mark.parametrize("seed", range(10))
def test_steps_that_begin_in_the_middle_of_a_history_answer_as_the_events_do(home, conn, seed):
    """The triggers came while the card was under way: its older events have no step, its newer ones do."""
    pick = random.Random(seed)
    tid = kb.create_task(conn, title="t")
    events = [_event(conn, tid, pick.choice(("review_requested", "assigned", "unblocked", "blocked", "commented")), pick.choice(PAYLOADS))
              for _ in range(16)]
    _mode(home, "on")
    for first in events[::3]:
        conn.execute("DELETE FROM review_steps WHERE event_id < ?", (first,))
        for before in (*events, sys.maxsize):
            assert krv.cycle_steps(conn, tid, before) == kb._event_cycle_scan(conn, tid, before), (first, before)
            stamp = (events[4], True, False)
            assert krv.cycle_steps(conn, tid, before, stamp) == kb._event_cycle_scan(conn, tid, before, stamp), (first, before)
            entered = wake._review_entry_id(kb, conn, tid, before)
            _mode(home, "off")
            assert entered == wake._review_entry_id(kb, conn, tid, before), (first, before)
            _mode(home, "on")


def test_an_archive_from_before_the_steps_gets_them_at_import(home, conn, tmp_path, monkeypatch, caplog):
    tid = _handed_and_swapped(conn)
    real = transfer._scrub_local_state

    def older_build(snapshot):
        real(snapshot)
        snapshot.executescript("DROP TRIGGER trg_events_review_step; DROP TRIGGER trg_events_review_step_edit; DROP TABLE review_steps;")
    with monkeypatch.context() as m:
        m.setattr(transfer, "_scrub_local_state", older_build)
        archive = transfer.export_board("default", str(tmp_path / "old"))["archive"]
    board = transfer.import_board(archive, slug="old")["board"]
    _mode(home, "on")
    with kb.connect_closing(board=board) as copy:
        assert [tuple(r) for r in copy.execute("SELECT kind, phase, assignee, source FROM review_steps WHERE task_id = ?", (tid,))] == [
            tuple(r)[:3] + ("imported",) for r in conn.execute("SELECT kind, phase, assignee FROM review_steps WHERE task_id = ?", (tid,))]
        assert kb._review_cycle_scan(copy, tid) == (["human:two"], True) and _wake_is_fresh(copy, tid)
    assert "records_unfilled" not in caplog.text


@pytest.mark.parametrize("name", ["prs", "reviews", "decisions"])
@pytest.mark.parametrize("args", [("--undo",), ("--undo", "--apply")])
def test_undo_is_refused_while_a_switch_that_reads_its_rows_is_on(home, conn, capsys, args, name):
    tid = _handed_and_swapped(conn)
    conn.execute("DELETE FROM review_steps")
    krs.fill_review_steps(conn, tid)
    rec.switch(home, **{name: "on"})
    steps = conn.execute("SELECT count(*) FROM review_steps").fetchone()[0]
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, *args) == 1 and f"records.{name} is on" in capsys.readouterr().err
    assert conn.execute("SELECT count(*) FROM review_steps WHERE source = 'rebuilt'").fetchone()[0] == steps > 0
    rec.switch(home, **{name: "off"})
    assert _cli(*base, *args) == 0


def test_a_rebuild_repairs_the_reviewer_after_a_plain_sqlite_move(home, conn):
    """Accepted, not prevented: a shell that moves a card into review writes no cycle. The check finds it."""
    tid = _handed_and_swapped(conn)
    _mode(home, "on")
    for status, who in (("ready", "worker"), ("review", "human:three")):
        with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw, raw:
            raw.execute("UPDATE tasks SET status = ?, assignee = ? WHERE id = ?", (status, who, tid))
    assert kb._latest_review_provenance(conn, tid) == "human:two"   # the stale one
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--check") == 1 and _cli(*base, "--apply") == 0
    assert kb._latest_review_provenance(conn, tid) == "human:three"


def test_the_steps_can_be_dropped_for_a_rollback_and_come_back(home, conn):
    """The order in docs/ontology/d1-reviews-switch-runbook.md. The next open by this build makes them again."""
    tid = _handed_and_swapped(conn)
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:
        raw.executescript("BEGIN IMMEDIATE; DROP TRIGGER trg_events_review_step; DROP TRIGGER trg_events_review_step_edit; "
                          "DROP TABLE review_steps; COMMIT;")
        raw.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'assigned', '{}', 1)", (tid,))
        raw.commit()
    kbc._INITIALIZED_PATHS.clear()   # another process
    with kb.connect_closing() as again:
        assert again.execute("SELECT count(*) FROM review_steps").fetchone()[0] == 0
        _event(again, tid, "blocked", {})
        assert [r[0] for r in again.execute("SELECT kind FROM review_steps")] == ["blocked"]


def test_undo_keeps_a_step_whose_event_is_pruned(home, conn):
    """Nothing could write it again. The steps that their events still tell go, as before."""
    tid = _handed_and_swapped(conn)
    conn.execute("DELETE FROM review_steps")
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--apply") == 0
    first, *rest = [r[0] for r in conn.execute("SELECT event_id FROM review_steps WHERE source = 'rebuilt' ORDER BY event_id")]
    assert rest
    conn.execute("DELETE FROM task_events WHERE id = ?", (first,))
    assert _cli(*base, "--undo", "--apply") == 0
    assert [r[0] for r in conn.execute("SELECT event_id FROM review_steps WHERE task_id = ?", (tid,))] == [first]
