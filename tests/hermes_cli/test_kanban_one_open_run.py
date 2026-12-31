"""Ontology D3-04: the database allows one open run per card, and writes the card's claim columns from that run."""
from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import tarfile
import threading

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_waits as waits

CLAIM = ("claim_lock", "claim_expires", "worker_pid", "worker_started_at", "last_heartbeat_at")
NO_CLAIM = (None,) * 5
OBJECTS = {"idx_runs_one_open", "trg_runs_claim_open", "trg_runs_claim_change"}


@pytest.fixture
def db(tmp_path, monkeypatch):
    rec.isolate(tmp_path, monkeypatch)
    return kb.init_db()


@pytest.fixture
def conn(db):
    with kb.connect_closing() as c:
        yield c


def _claim(conn, table, key):
    return tuple(conn.execute(f"SELECT {', '.join(CLAIM)} FROM {table} WHERE id = ?", (key,)).fetchone())


def _open_runs(conn, tid):
    return [r[0] for r in conn.execute("SELECT id FROM task_runs WHERE task_id = ? AND ended_at IS NULL", (tid,))]


def _add_run(conn, tid, *claim, ended_at=None):
    return conn.execute(f"INSERT INTO task_runs (task_id, status, started_at, ended_at, {', '.join(CLAIM)}) "
                        "VALUES (?, 'running', 1, ?, ?, ?, ?, ?, ?)", (tid, ended_at, *(claim or NO_CLAIM))).lastrowid


def _objects(conn):
    return OBJECTS & {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}


def _as_before_this_slice(conn):
    """The same board as the code before D3-04 left it."""
    conn.execute("DROP INDEX idx_runs_one_open")
    conn.execute("DROP TRIGGER trg_runs_claim_open")
    conn.execute("DROP TRIGGER trg_runs_claim_change")


def test_a_second_open_run_is_refused(conn):
    tid = kb.create_task(conn, title="c", assignee="w")
    first = _add_run(conn, tid)
    with pytest.raises(sqlite3.IntegrityError):
        _add_run(conn, tid)
    ended = _add_run(conn, tid, ended_at=2)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE task_runs SET ended_at = NULL WHERE id = ?", (ended,))
    conn.execute("UPDATE task_runs SET ended_at = 3 WHERE id = ?", (first,))
    assert _open_runs(conn, tid) == [] and _add_run(conn, tid)


def test_the_card_copies_its_open_run_without_an_update_of_tasks(conn):
    tid = kb.create_task(conn, title="c", assignee="w")
    other = kb.create_task(conn, title="other", assignee="w")
    assert kb.claim_task(conn, other, claimer="h:9")
    before = _claim(conn, "tasks", other)
    run = _add_run(conn, tid, "h:1", 100, None, None, None)
    assert _claim(conn, "tasks", tid) == ("h:1", 100, None, None, None)
    conn.execute("UPDATE task_runs SET claim_expires = 200, worker_pid = 7, worker_started_at = 'f', "
                 "last_heartbeat_at = 150 WHERE id = ?", (run,))
    assert _claim(conn, "tasks", tid) == ("h:1", 200, 7, "f", 150)
    conn.execute("UPDATE task_runs SET ended_at = 160 WHERE id = ?", (run,))
    assert _claim(conn, "tasks", tid) == NO_CLAIM
    assert _claim(conn, "task_runs", run)[2:4] == (7, "f")   # the reaper still finds the process

    successor = _add_run(conn, tid, "h:2", 300, 8, "g", 250)
    conn.execute("UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (run,))   # the reaper
    assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", successor) == ("h:2", 300, 8, "g", 250)
    assert _claim(conn, "tasks", other) == before


def test_every_step_of_a_run_keeps_both_copies_equal(conn):
    tid = kb.create_task(conn, title="c", assignee="w")
    for kind in ("needs_input", "capability"):   # the second run starts with nothing of the first
        assert kb.claim_task(conn, tid, claimer="h:1")
        (run,) = _open_runs(conn, tid)
        assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", run) != NO_CLAIM
        assert _claim(conn, "tasks", tid)[2:] == (None, None, None)
        kbd._set_worker_pid(conn, tid, 999_999_9, run_id=run)
        assert kbd.heartbeat_worker(conn, tid, expected_run_id=run)
        assert kb.heartbeat_claim(conn, tid, claimer="h:1", ttl_seconds=9999)
        assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", run)
        assert None not in _claim(conn, "tasks", tid)
        assert kb.block_task(conn, tid, reason="r", kind=kind, expected_run_id=run)
        assert _claim(conn, "tasks", tid) == NO_CLAIM and _open_runs(conn, tid) == []
        assert kb.unblock_task(conn, tid)


def test_two_claimers_on_one_card_have_one_winner(db, conn):
    for n in range(10):
        tid = kb.create_task(conn, title=f"race {n}", assignee="w")
        gate, won, failed = threading.Barrier(2), [], []

        def claimer(name):
            try:
                with kb.connect_closing() as own:
                    gate.wait()
                    if kb.claim_task(own, tid, claimer=name):
                        won.append(name)
            except Exception as exc:  # noqa: BLE001 - reported by the assertion
                failed.append(exc)

        threads = [threading.Thread(target=claimer, args=(f"h:{i}",)) for i in (1, 2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert failed == [] and len(won) == 1
        (run,) = _open_runs(conn, tid)
        assert _claim(conn, "tasks", tid)[0] == _claim(conn, "task_runs", run)[0] == won[0]


@pytest.mark.parametrize("status", ["ready", "review"])
def test_a_leaked_open_run_the_card_does_not_name_does_not_stop_a_claim(conn, status):
    tid = kb.create_task(conn, title="c", assignee="w")
    leaked = _add_run(conn, tid)
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
    waits.reconcile(conn, [tid])
    claim = kb.claim_task if status == "ready" else kb.claim_review_task
    assert claim(conn, tid, claimer="h:1")
    (run,) = _open_runs(conn, tid)
    assert run != leaked and conn.execute("SELECT outcome FROM task_runs WHERE id = ?", (leaked,)).fetchone()[0] == "reclaimed"
    assert _claim(conn, "tasks", tid)[0] == "h:1"


@pytest.mark.parametrize("status", ["ready", "review"])
def test_a_leaked_run_whose_worker_registered_itself_and_lives_keeps_the_card(conn, status):
    """The launcher died before it recorded the spawn: ``worker_registered`` is the only record of the process."""
    tid = kb.create_task(conn, title="c", assignee="w")
    assert kb.claim_task(conn, tid)
    (run,) = _open_runs(conn, tid)
    worker = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert kbd.adopt_worker_pid(conn, tid, run, worker.pid)
        held = _claim(conn, "tasks", tid)
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        claim = kb.claim_task if status == "ready" else kb.claim_review_task
        assert claim(conn, tid) is None
        assert _open_runs(conn, tid) == [run] and _claim(conn, "tasks", tid) == held
    finally:
        worker.communicate()
    assert claim(conn, tid) and _open_runs(conn, tid) != [run]


# --- the migration --------------------------------------------------------------------------------

def test_the_migration_ends_runs_and_claims_of_closed_cards_only(db):
    with kb.connect_closing() as conn:
        _as_before_this_slice(conn)
        cards = {}
        for status in ("done", "archived", "cancelled", "running"):
            tid = cards[status] = kb.create_task(conn, title=status, assignee="w")
            run = _add_run(conn, tid, "h:1", 100, 7, "f", 50)
            conn.execute("UPDATE tasks SET status = ?, current_run_id = ?, claim_lock = 'h:1', claim_expires = 100, "
                         "worker_pid = 7, worker_started_at = 'f', last_heartbeat_at = 50 WHERE id = ?", (status, run, tid))
        left = kb.create_task(conn, title="a claim without a run", assignee="w")
        conn.execute("UPDATE tasks SET status = 'done', claim_lock = 'h:1' WHERE id = ?", (left,))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert _objects(conn) == OBJECTS
        running = cards.pop("running")
        assert _claim(conn, "tasks", running) == _claim(conn, "task_runs", _open_runs(conn, running)[0]) == ("h:1", 100, 7, "f", 50)
        assert _claim(conn, "tasks", left) == NO_CLAIM
        for tid in cards.values():
            row = conn.execute("SELECT * FROM task_runs WHERE task_id = ?", (tid,)).fetchone()
            assert (row["status"], row["outcome"], row["worker_pid"]) == ("reclaimed", "reclaimed", 7) and row["ended_at"]
            assert _claim(conn, "tasks", tid) == NO_CLAIM and kb.get_task(conn, tid).current_run_id is None


def test_opening_a_migrated_board_costs_the_same_however_many_cards_are_closed(conn):
    def steps():
        """SQLite's own instruction count: it grows with every row a statement visits."""
        count = 0

        def step():
            nonlocal count
            count += 1

        conn.set_progress_handler(step, 1)
        kbc._settle_open_runs(conn)
        conn.set_progress_handler(None, 0)
        return count

    running = kb.create_task(conn, title="running", assignee="w")
    assert kb.claim_task(conn, running, claimer="h:1")
    before = steps()
    conn.executemany("INSERT INTO tasks (id, title, status, created_at) VALUES (?, 'closed', ?, 1)",
                     [(f"t_{n}", ("done", "archived", "cancelled")[n % 3]) for n in range(300)])
    assert before and steps() < before + 300   # not one step per closed card


@pytest.mark.parametrize("status, ender", [
    ("done", "the next open"), ("archived", "the next open"), ("cancelled", "the next open"),
    ("done", "the reaper"), ("archived", "the reaper")])   # the reaper does not read cancelled cards
def test_a_running_card_closed_by_a_raw_update_loses_its_claim_with_its_run(db, conn, status, ender):
    """Such a write leaves claim, run and pointer behind; nothing walks the closed cards for them any more."""
    tid = kb.create_task(conn, title="c", assignee="w")
    assert kb.claim_task(conn, tid, claimer="h:1")
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
    assert _claim(conn, "tasks", tid) != NO_CLAIM
    kb.init_db() if ender == "the next open" else kb.end_orphaned_terminal_runs(conn)
    assert _open_runs(conn, tid) == [] and _claim(conn, "tasks", tid) == NO_CLAIM


def test_a_board_with_two_open_runs_for_a_card_opens_without_the_index(db, caplog):
    with kb.connect_closing() as conn:
        _as_before_this_slice(conn)
        tid, free = (kb.create_task(conn, title=t, assignee="w") for t in ("double", "free"))
        stale = _add_run(conn, tid)
        assert kb.get_task(conn, tid) and conn.execute(
            "UPDATE tasks SET status = 'running', current_run_id = ? WHERE id = ?", (_add_run(conn, tid), tid))
    with caplog.at_level(logging.ERROR):
        kb.init_db()
    (error,) = [r for r in caplog.records if "two open runs" in r.getMessage()]
    assert tid in error.getMessage() and free not in error.getMessage()
    with kb.connect_closing() as conn:
        assert _objects(conn) == OBJECTS - {"idx_runs_one_open"}
        assert kb.claim_task(conn, free, claimer="h:1") and _claim(conn, "tasks", free)[0] == "h:1"
        conn.execute("UPDATE task_runs SET ended_at = 2 WHERE id = ?", (stale,))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert _objects(conn) == OBJECTS


def test_the_first_migration_keeps_what_the_card_says_about_its_worker(db):
    """A run in flight from before ``task_runs.worker_started_at`` has no fingerprint; its next heartbeat must not
    erase the card's."""
    with kb.connect_closing() as conn:
        _as_before_this_slice(conn)
        tid = kb.create_task(conn, title="c", assignee="w")
        run = _add_run(conn, tid, "h:1", 100, 7, None, 50)
        conn.execute("UPDATE tasks SET status = 'running', current_run_id = ?, claim_lock = 'h:1', claim_expires = 100, "
                     "worker_pid = 7, worker_started_at = 'f', last_heartbeat_at = 50 WHERE id = ?", (run, tid))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert kbd.heartbeat_worker(conn, tid)
        assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", run)
        assert _claim(conn, "tasks", tid)[:4] == ("h:1", 100, 7, "f")


def test_a_running_card_without_its_run_pointer_gets_it_back(db):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="w")
        assert kb.claim_task(conn, tid, claimer="h:1")
        (run,) = _open_runs(conn, tid)
        conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (tid,))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert _open_runs(conn, tid) == [run] and kb.get_task(conn, tid).current_run_id == run


def test_a_rebuilt_run_table_has_the_index_and_the_triggers(db):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="w")
        assert kb.claim_task(conn, tid, claimer="h:1")
        before = _claim(conn, "tasks", tid)
        create = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'task_runs'").fetchone()[0]
        # A board old enough to need the rebuild has no triggers yet.
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("CREATE TEMP TABLE moved AS SELECT * FROM task_runs")
        conn.execute("DROP TABLE task_runs")
        conn.execute(create.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "TEXT PRIMARY KEY"))
        conn.execute("INSERT INTO task_runs SELECT * FROM moved")
        conn.execute("DROP TABLE temp.moved")
        assert _objects(conn) == set() and kbc._table_has_drifted(conn, "task_runs")
    kb.init_db()
    with kb.connect_closing() as conn:
        assert _objects(conn) == OBJECTS and not kbc._table_has_drifted(conn, "task_runs")
        assert _claim(conn, "tasks", tid) == before
        with pytest.raises(sqlite3.IntegrityError):
            _add_run(conn, tid)


def _legacy_runs(conn, *rows):
    """``task_runs`` from before integer ids, claims and ``ended_at``: such a board has no triggers yet."""
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE task_runs")
    conn.execute("CREATE TABLE task_runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, profile TEXT, "
                 "status TEXT NOT NULL, started_at INTEGER NOT NULL)")
    conn.executemany("INSERT INTO task_runs VALUES (?, ?, 'w', ?, ?)", rows)


def test_a_finished_run_from_before_end_times_stays_what_it_was(db):
    with kb.connect_closing() as conn:
        done, ready = (kb.create_task(conn, title=t, assignee="w") for t in ("done", "ready"))
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (done,))
        _legacy_runs(conn, ("r-1", done, "done", 10), ("r-2", ready, "blocked", 20), ("r-3", ready, "blocked", 30))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert [tuple(r) for r in conn.execute("SELECT task_id, status, outcome, ended_at FROM task_runs ORDER BY id")] == [
            (done, "done", None, 10), (ready, "blocked", None, 20), (ready, "blocked", None, 30)]
        assert _objects(conn) == OBJECTS


def test_a_running_card_of_a_legacy_board_points_at_its_renumbered_run(db):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="w")
        conn.execute("UPDATE tasks SET status = 'running', claim_lock = 'h:1', claim_expires = 100 WHERE id = ?", (tid,))
        _legacy_runs(conn, ("r-0", tid, "crashed", 10), ("r-1", tid, "running", 20))
    kb.init_db()
    with kb.connect_closing() as conn:
        (run,) = _open_runs(conn, tid)
        assert kb.get_task(conn, tid).current_run_id == run
        assert kb.heartbeat_claim(conn, tid, claimer="h:1")
        assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", run) and _claim(conn, "tasks", tid)[0] == "h:1"


def test_renumbered_runs_do_not_swap_the_pointers_of_two_running_cards(db):
    with kb.connect_closing() as conn:
        a, b, idle = (kb.create_task(conn, title=t, assignee="w") for t in ("a", "b", "idle"))
        for tid, lock, pointer in ((a, "h:a", 1), (b, "h:b", 2)):
            conn.execute("UPDATE tasks SET status = 'running', claim_lock = ?, claim_expires = 100, current_run_id = ? "
                         "WHERE id = ?", (lock, pointer, tid))
        conn.execute("UPDATE tasks SET current_run_id = 1 WHERE id = ?", (idle,))
        _legacy_runs(conn, ("2", b, "running", 10), ("1", a, "running", 20))
    kb.init_db()
    with kb.connect_closing() as conn:
        for tid in (a, b):
            assert [kb.get_task(conn, tid).current_run_id] == _open_runs(conn, tid)
        assert kb.get_task(conn, idle).current_run_id is None
        before = _claim(conn, "tasks", b)
        assert before[:2] == ("h:b", 100) and kb.heartbeat_claim(conn, a, claimer="h:a")
        assert _claim(conn, "tasks", b) == before and _claim(conn, "tasks", a)[1] > 100


def test_ending_a_finished_run_keeps_the_claim_of_a_card_that_still_runs(db):
    """On a board that already has the triggers."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="w")
        old = _add_run(conn, tid)
        conn.execute("UPDATE task_runs SET status = 'blocked' WHERE id = ?", (old,))
        conn.execute("DROP INDEX idx_runs_one_open")  # legacy pair: the finished run still lacks an end time
        live = _add_run(conn, tid)
        conn.execute("UPDATE tasks SET status = 'running', current_run_id = ? WHERE id = ?", (live, tid))
        conn.execute("UPDATE task_runs SET claim_lock = 'h:1', claim_expires = 100, worker_pid = 7, "
                     "worker_started_at = 'f', last_heartbeat_at = 50 WHERE id = ?", (live,))
    kb.init_db()
    with kb.connect_closing() as conn:
        (run,) = _open_runs(conn, tid)
        assert run != old and kb.get_task(conn, tid).current_run_id == run and _objects(conn) == OBJECTS
        assert _claim(conn, "tasks", tid) == _claim(conn, "task_runs", run) == ("h:1", 100, 7, "f", 50)


@pytest.mark.parametrize("status", ["ready", "review"])
def test_ending_the_only_finished_run_of_a_waiting_card_frees_the_card(db, status):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="w")
        old = _add_run(conn, tid)
        conn.execute("UPDATE task_runs SET status = 'blocked' WHERE id = ?", (old,))
        conn.execute("UPDATE tasks SET status = ?, current_run_id = NULL, claim_lock = 'h:1', claim_expires = 100 "
                     "WHERE id = ?", (status, tid))
    kb.init_db()
    with kb.connect_closing() as conn:
        assert _open_runs(conn, tid) == [] and _claim(conn, "tasks", tid) == NO_CLAIM
        waits.reconcile(conn, [tid])
        claim = kb.claim_task if status == "ready" else kb.claim_review_task
        assert claim(conn, tid, claimer="h:2") and _claim(conn, "tasks", tid)[0] == "h:2"


def test_opening_a_migrated_board_again_changes_no_schema(db):
    """Any DDL makes every other process initialize the board again (t_9fc68c9f)."""
    def version():
        with sqlite3.connect(db) as raw:
            return raw.execute("PRAGMA schema_version").fetchone()[0]

    before = version()
    kb.init_db()
    assert version() == before


# --- a board that travels -------------------------------------------------------------------------

def test_an_export_of_a_running_card_and_its_import_keep_the_runs_and_drop_the_claim(conn, tmp_path):
    from hermes_cli import kanban_transfer as kt

    tid = kb.create_task(conn, title="c", assignee="w")
    assert kb.claim_task(conn, tid, claimer="h:1")
    assert kb.block_task(conn, tid, reason="r", kind="needs_input") and kb.unblock_task(conn, tid)
    assert kb.claim_task(conn, tid, claimer="h:2")
    archive = kt.export_board("default", str(tmp_path / "b"))["archive"]
    slug = kt.import_board(archive)["board"]
    with kb.connect_closing(board=slug) as copy:
        assert _objects(copy) == OBJECTS
        assert _claim(copy, "tasks", tid) == NO_CLAIM and _open_runs(copy, tid) == []
        assert copy.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0] == 2
        assert kb.claim_task(copy, tid, claimer="h:3") and _claim(copy, "tasks", tid)[0] == "h:3"
    assert _claim(conn, "tasks", tid)[0] == "h:2"


def test_an_export_of_a_card_with_two_open_runs_imports_both(conn, tmp_path):
    """The import replaces a conflicting row, so no export may carry one: the export ends the running runs, and the
    schema pass on the archive ends the finished ones without an end time."""
    from hermes_cli import kanban_transfer as kt

    cards = {}
    _as_before_this_slice(conn)
    for status in ("running", "blocked"):
        tid = cards[status] = kb.create_task(conn, title=status, assignee="w")
        for _ in range(2):
            conn.execute("UPDATE task_runs SET status = ? WHERE id = ?", (status, _add_run(conn, tid)))
    slug = kt.import_board(kt.export_board("default", str(tmp_path / "b"))["archive"])["board"]
    with kb.connect_closing(board=slug) as copy:
        assert _objects(copy) == OBJECTS
        for tid in cards.values():
            assert copy.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0] == 2
            assert _open_runs(copy, tid) == []


def test_an_archive_with_two_running_open_runs_for_a_card_imports_both(conn, tmp_path):
    """Hand-made or damaged: an export ends the running runs first."""
    from hermes_cli import kanban_transfer as kt

    tid = kb.create_task(conn, title="c", assignee="w")
    archive = kt.export_board("default", str(tmp_path / "b"))["archive"]
    with tarfile.open(archive) as tar:
        tar.extractall(tmp_path / "x", filter="data")
    with sqlite3.connect(tmp_path / "x" / "default" / "kanban.db") as staged:
        _as_before_this_slice(staged)
        runs = [_add_run(staged, tid, f"h:{n}", 100, n, None, 50) for n in (1, 2)]
        staged.execute("UPDATE tasks SET status = 'running', current_run_id = ? WHERE id = ?", (runs[1], tid))
    staged.close()
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "x" / "default", "default")
    result = kt.import_board(archive)
    assert result["counts"]["task_runs"] == 2
    with kb.connect_closing(board=result["board"]) as copy:
        assert [tuple(r) for r in copy.execute("SELECT id, task_id, status, ended_at IS NULL FROM task_runs ORDER BY id")] == [
            (run, tid, "released", 0) for run in runs]
        assert _objects(copy) == OBJECTS and _claim(copy, "tasks", tid) == NO_CLAIM
        assert kb.claim_task(copy, tid, claimer="h:3")


def test_a_journal_replay_over_a_migrated_snapshot_keeps_the_claim(db, conn, tmp_path):
    from hermes_cli.kanban_journal_replay import replay_into

    tid = kb.create_task(conn, title="c", assignee="w")
    assert kb.claim_task(conn, tid, claimer="h:1")
    with sqlite3.connect(tmp_path / "snapshot.db") as snapshot:
        conn.backup(snapshot)
    kb.add_comment(conn, tid, "ace", "written after the snapshot")
    replay_into("default", tmp_path / "snapshot.db", tmp_path / "out.db", since=0)
    with sqlite3.connect(tmp_path / "out.db") as out:
        assert _objects(out) == OBJECTS
        assert _claim(out, "tasks", tid) == _claim(conn, "tasks", tid)
