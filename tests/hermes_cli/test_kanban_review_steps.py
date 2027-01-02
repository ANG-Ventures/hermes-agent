"""``review_steps``: what each event did to a card's review, kept by the board file and read instead of the events."""
from __future__ import annotations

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
