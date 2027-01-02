"""t_5686e5b5: a card that is not done or archived has on the live board every comment, run and event that kanban-archive.db
held for it; events that rule R4 deleted more than 7 days after a close are not brought back."""
from __future__ import annotations

import contextlib
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, record_switch
from hermes_cli.kanban_status_move import _set_status_direct
from tests.hermes_cli.test_kanban_archive_readers import _done_card, _move_out

TABLES = ("task_comments", "task_runs", "task_events")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir()
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def _reopen(conn, card):
    ok, why = kb.reopen_task(conn, card, actor="t", reason="its PR is still open")
    if not ok:
        raise ValueError(why)


def _move_status(conn, card):
    assert _set_status_direct(conn, card, "todo")


def _reopen_parent(conn, card):
    parent, = conn.execute("SELECT parent_id FROM task_links WHERE child_id = ?", (card,)).fetchone()
    assert _set_status_direct(conn, parent, "todo")


PATHS = {"reopen_task": _reopen, "status_move_from_done": _move_status, "status_move_from_archived": _move_status,
         "descendant_of_a_reopened_card": _reopen_parent}


def _closed_card(conn, path: str) -> str:
    card = _done_card(conn)
    if path == "status_move_from_archived":
        assert kb.archive_task(conn, card)
    if path == "descendant_of_a_reopened_card":
        kb.link_tasks(conn, _done_card(conn, "its parent"), card)
        assert kb.get_task(conn, card).status == "done"
    return card


def _live(conn, card) -> dict:
    """What a reader of the board file alone sees: ``{table: {id: row}}``."""
    return {t: {r["id"]: dict(r) for r in conn.execute(f"SELECT * FROM main.{t} WHERE task_id = ?", (card,))} for t in TABLES}


@pytest.mark.parametrize("path", PATHS)
def test_an_open_card_has_every_row_kanban_archive_held_but_not_the_events_r4_deleted(conn, path):
    card = _closed_card(conn, path)
    with kb.write_txn(conn):   # R4 takes one event to its own file before the other rows move
        gone, = conn.execute("SELECT MIN(id) FROM task_events WHERE task_id = ?", (card,)).fetchone()
        conn.execute("DELETE FROM task_events WHERE id = ?", (gone,))
    before = _live(conn, card)
    assert all(before.values())
    archive = _move_out(conn, card)
    with contextlib.closing(sqlite3.connect(archive.with_name("kanban-events-archive.db"))) as r4:
        r4.execute("CREATE TABLE archived_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, rule TEXT)")
        r4.execute("INSERT INTO archived_events VALUES (?, ?, 'created', 'R4_terminal_full')", (gone, card))
        r4.commit()
    PATHS[path](conn, card)
    after = _live(conn, card)
    assert kb.get_task(conn, card).status not in ("done", "archived")
    for run in after["task_runs"].values():   # reopen_task voids it: the next test
        run["outcome"] = "completed" if run["outcome"] == "voided" else run["outcome"]
    assert {t: {i: after[t].get(i) for i in before[t]} for t in TABLES} == before
    assert gone not in after["task_events"]


def test_a_reopen_voids_the_successful_run_that_had_moved(conn):
    card = _done_card(conn)
    run, = conn.execute("SELECT id FROM task_runs WHERE task_id = ? AND outcome = 'completed'", (card,)).fetchone()
    _move_out(conn, card)
    _reopen(conn, card)
    assert conn.execute("SELECT outcome FROM task_runs WHERE id = ?", (run,)).fetchone()[0] == "voided"
    payload, = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'reopened'", (card,)).fetchone()
    assert json.loads(payload)["voided_run_id"] == run


@pytest.mark.parametrize("path", PATHS)
def test_a_reopen_is_refused_and_writes_nothing_when_the_archive_cannot_be_read(conn, path):
    card = _closed_card(conn, path)
    _move_out(conn, card).write_bytes(b"not a database, and long enough to be read as a damaged one" * 40)
    dump = list(conn.iterdump())
    with pytest.raises(ValueError, match="kanban-archive.db, which cannot be read"):
        PATHS[path](conn, card)
    assert list(conn.iterdump()) == dump


def test_a_row_id_that_another_card_has_refuses_the_reopen_before_any_write(conn):
    card, other = _done_card(conn), _done_card(conn, "other")
    event, = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (card,)).fetchone()
    _move_out(conn, card)
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (id, task_id, kind, created_at) VALUES (?, ?, 'edited', 1)", (event, other))
    dump = list(conn.iterdump())
    with pytest.raises(ValueError, match="another card's row in task_events"):
        _reopen(conn, card)
    assert list(conn.iterdump()) == dump


def test_a_row_that_is_on_the_board_already_stays_as_it_is(conn):
    card = _done_card(conn)
    _move_out(conn, card)
    _reopen(conn, card)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'edited since' WHERE task_id = ?", (card,))
        conn.execute("UPDATE tasks SET status = 'done', completed_at = 1 WHERE id = ?", (card,))
    before = _live(conn, card)
    _reopen(conn, card)
    after = _live(conn, card)
    assert after["task_comments"] == before["task_comments"] and after["task_runs"] == before["task_runs"]


def test_an_old_review_event_that_comes_back_opens_no_review(conn, monkeypatch):
    monkeypatch.setattr(record_switch, "write_mode", lambda name: "on")
    card = _done_card(conn)
    with kb.connect_closing() as own:   # the trigger is made when a connection opens
        payload = json.dumps({"reviewer": "r", "source": "lifecycle_entry_repair"})
        with kb.write_txn(own):
            own.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'review_requested', ?, 1)",
                        (card, payload))
            assert own.execute("DELETE FROM review_cycles WHERE task_id = ?", (card,)).rowcount == 1   # a new one does
        _move_out(own, card)
        _move_status(own, card)
        assert own.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'review_requested'",
                           (card,)).fetchone()[0] == payload
        assert own.execute("SELECT COUNT(*) FROM review_cycles WHERE task_id = ?", (card,)).fetchone()[0] == 0
