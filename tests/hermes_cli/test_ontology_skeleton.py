"""D2 records (slice S01): the wait triggers and their switch; and boards shared with code that predates them."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def _raw_status(db, tid, status):
    """A writer that is not the kernel: plain sqlite3, no hook, no event."""
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET status = ?, next_eligible_at = 9999999999 WHERE id = ?", (status, tid))
    conn.commit()
    conn.close()


def _waits(conn, tid):
    return [tuple(r) for r in conn.execute("SELECT scope, kind, source, state FROM task_waits WHERE task_id = ? "
                                           "ORDER BY id", (tid,))]


def test_a_card_blocked_by_raw_sql_gets_one_open_unknown_wait(home):
    rec.switch(home, waits="shadow")
    db = kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D2_TABLES, rec.D2_COLUMNS) == {}
        tid = kb.create_task(conn, title="t")
        opened = [("park", "unknown", "trigger", "open")]
        _raw_status(db, tid, "blocked")
        _raw_status(db, tid, "blocked")
        assert _waits(conn, tid) == opened
        _raw_status(db, tid, "scheduled")
        assert _waits(conn, tid) == opened
        _raw_status(db, tid, "ready")
        assert _waits(conn, tid) == [("park", "unknown", "trigger", "released")]


def test_the_triggers_follow_the_switch_on_a_live_board(home):
    db = kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        _raw_status(db, tid, "blocked")
        assert _waits(conn, tid) == []
        rec.switch(home, waits="shadow")
        other = kb.create_task(conn, title="any kernel write picks the switch up")
        assert kbc._initialization_is_current(conn)
        _raw_status(db, other, "blocked")
        assert len(_waits(conn, other)) == 1
        rec.switch(home, waits="off")
        third = kb.create_task(conn, title="and drops them again")
        _raw_status(db, third, "blocked")
        assert _waits(conn, third) == [] and kbc._initialization_is_current(conn)
        rec.switch(home, waits="shadow")
        with kb.connect_closing() as short_lived:
            kb.create_task(short_lived, title="another process installs them")
        rec.switch(home, waits="off")
        fourth = kb.create_task(conn, title="and a connection that never saw them drops them")
        _raw_status(db, fourth, "blocked")
        assert _waits(conn, fourth) == []


OPEN, RELEASED = ("park", "unknown", "trigger", "open"), ("park", "unknown", "trigger", "released")


@pytest.mark.parametrize("nested", [False, True], ids=["write_txn", "inside a caller's transaction"])
@pytest.mark.parametrize("before, after, rows", [("off", "shadow", [OPEN]), ("shadow", "off", [])])
def test_the_first_kernel_write_after_a_switch_change_already_follows_it(home, before, after, rows, nested):
    rec.switch(home, waits=before)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="ready before the change")
        rec.switch(home, waits=after)
        if nested:
            conn.execute("BEGIN IMMEDIATE")
            tid = kb.create_task(conn, title="t", initial_status="blocked")
            conn.execute("COMMIT")
        else:
            assert kb.block_task(conn, tid, kind="needs_input", reason="r")
        assert kb.get_task(conn, tid).status == "blocked" and _waits(conn, tid) == rows


def test_waits_of_cards_that_left_or_were_deleted_do_not_stay_open(home):
    rec.switch(home, waits="shadow")
    db = kb.init_db()
    with kb.connect_closing() as conn:
        left, stays, gone = (kb.create_task(conn, title=t, initial_status="blocked") for t in "abc")
        raw = sqlite3.connect(db)
        raw.execute("DELETE FROM tasks WHERE id = ?", (gone,))
        raw.commit()
        raw.close()
        assert _waits(conn, gone) == []
        rec.switch(home, waits="off")
        assert kb.unblock_task(conn, left)
        assert _waits(conn, left) == [OPEN]             # off: nobody records it
        rec.switch(home, waits="shadow")
        assert kb.block_task(conn, left, kind="needs_input", reason="again")
        assert _waits(conn, left) == [RELEASED, OPEN] and _waits(conn, stays) == [OPEN]


def test_a_file_without_the_table_gets_no_trigger(home):
    from hermes_cli.kanban_lifecycle_guards import wait_trigger_changes

    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
    assert wait_trigger_changes(conn, True) == {}
    conn.execute("CREATE TABLE task_waits (id TEXT)")
    assert set(wait_trigger_changes(conn, True)) == {f"tasks_wait_{t}" for t in ("insert", "enter", "leave", "delete")}


# --- code that knows nothing of the records ------------------------------------------------------

def _older_code_opens_and_writes(db):
    """What a process started before the deploy does to a board: its own schema script and triggers, then its writes,
    in its own shapes (``kanban_continuation`` inserts a link by position, obligations are read as ``cls(**row)``)."""
    from hermes_cli import kanban_lifecycle_guards as guards
    from hermes_cli import kanban_records_schema as krs
    from hermes_cli.kanban_work_obligations import Obligation

    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    old_schema = kb.SCHEMA_SQL.replace(krs.TABLES_SQL, "")
    assert "task_waits" not in old_schema
    conn.executescript(old_schema)
    guards.install(conn)
    conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_old', 'old', 'ready', 1)")
    conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_old', 'ace', 'b', 1)")
    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_old', 'commented', 1)")
    conn.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES ('t_old', 'running', 1)")
    conn.execute("INSERT INTO kanban_notify_subs (task_id, platform, chat_id, created_at) VALUES ('t_old', 'x', '1', 1)")
    conn.execute("INSERT OR IGNORE INTO task_links VALUES(?,?,'derived-from')", ("t_old", "t_child"))
    conn.execute("INSERT INTO obligations (id, task_id, source_key, class, holder_kind, state, state_since, created_at, "
                 "updated_at) VALUES ('ob', 't_old', 'blocked:1', 'decision', 'operator', 'open_unclaimed', 1, 1, 1)")
    assert Obligation.from_row(conn.execute("SELECT * FROM obligations").fetchone()).task_id == "t_old"
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = 't_old'")
    conn.execute("UPDATE kanban_initialization SET signature = 'older code'")
    conn.close()
    kbc._INITIALIZED_PATHS.discard(str(db.resolve()))


@pytest.mark.parametrize("waits", ["off", "shadow"])
def test_older_code_keeps_working_on_a_migrated_board(home, waits):
    rec.switch(home, waits=waits)
    db = kb.init_db()
    _older_code_opens_and_writes(db)
    with kb.connect_closing() as conn:   # current code again: nothing lost, nothing to repair
        for tables, added in ((rec.D1_TABLES, {}), (rec.D2_TABLES, rec.D2_COLUMNS), (rec.D3_TABLES, rec.D3_COLUMNS)):
            assert rec.missing(conn, tables, added) == {}
        assert kb.get_task(conn, "t_old").status == "blocked"
        assert [w[1] for w in _waits(conn, "t_old")] == ([] if waits == "off" else ["unknown"])
        assert kb.unblock_task(conn, "t_old") and len(kb.list_comments(conn, "t_old")) == 1


def test_tables_older_code_uses_by_position_are_not_widened(home):
    from dataclasses import fields

    from hermes_cli.kanban_work_obligations import Obligation

    kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.columns(conn, "task_links") == ["parent_id", "child_id", "kind"]
        assert {"class" if f.name == "cls" else f.name for f in fields(Obligation)} == set(rec.columns(conn, "obligations"))
