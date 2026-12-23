"""D3 records (slice D3-00): run workers, workspaces, owed wakes, board identity."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


@pytest.fixture
def conn(home):
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def test_a_legacy_board_opened_once_has_every_pinned_table_and_column(home):
    db = kb.init_db()
    rec.make_legacy(db)
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D3_TABLES, rec.D3_COLUMNS) == {}


def test_owe_twice_returns_one_row(conn):
    from hermes_cli import kanban_wakes as kw

    owed = dict(task_id="t_1", cause_event_id=5, recipient="cnv_1", trigger="completed")
    first, second = kw.owe(conn, **owed), kw.owe(conn, **owed)
    assert first[1] is True and second == (first[0], False)
    assert [w.id for w in kw.open_for(conn, recipient="cnv_1")] == [first[0]]


def test_a_wake_moves_by_compare_and_set(conn):
    from hermes_cli import kanban_wakes as kw

    wid, _ = kw.owe(conn, task_id="t_1", cause_event_id=5, recipient="cnv_1", trigger="completed", detail={"a": 1})
    claim = dict(holder="notifier", boot_id="b", lease_s=60)
    assert kw.claim(conn, wid, expected_gen=0, **claim)
    assert not kw.claim(conn, wid, expected_gen=0, **claim)         # lost the race
    assert not kw.claim(conn, wid, expected_gen=1, **claim)         # leased
    assert kw.defer(conn, wid, expected_gen=1, not_before=2**40, reason="load")
    assert not kw.claim(conn, wid, expected_gen=2, **claim)         # not due
    assert kw.defer(conn, wid, expected_gen=2, not_before=0, reason="now")
    assert kw.claim(conn, wid, expected_gen=3, holder="boomerang", boot_id="b", lease_s=-1)
    assert kw.claim(conn, wid, expected_gen=4, **claim)             # the lease ran out: another attempt, same row
    assert kw.attempts(conn, task_id="t_1", trigger="completed") == 3
    assert kw.settle(conn, wid, expected_gen=5, state="handled", outcome="ok")
    assert not kw.settle(conn, wid, expected_gen=6, state="dropped", outcome="late")
    assert kw.open_for(conn, task_id="t_1") == []


def test_one_row_per_worker_process(conn):
    from hermes_cli import kanban_run_workers as rw

    who = dict(run_id=1, task_id="t_1", process_host="studio", exec_host="ci-box", pid=42, fingerprint="b|1")
    first = rw.record(conn, recorded_by="launcher", reservation_id="r", **who)
    assert rw.record(conn, recorded_by="worker", **who) == first
    assert rw.end(conn, run_id=1, pid=42, exit_reason="clean", exit_code=0)
    assert not rw.end(conn, run_id=1, pid=42, exit_reason="reaped")
    (row,) = rw.for_run(conn, 1)
    assert (row.recorded_by, row.reservation_id, row.state, row.exit_reason) == ("launcher", "r", "ended", "clean")
    with pytest.raises(TypeError):
        rw.record(conn, recorded_by="worker", colour="red", **who)


def test_a_workspace_is_placed_moved_and_followed(conn):
    from hermes_cli import kanban_workspaces as ws

    owner, guest = kb.create_task(conn, title="owner"), kb.create_task(conn, title="guest")
    conn.execute("UPDATE tasks SET workspace_of = ? WHERE id = ?", (owner, guest))
    at = dict(host="ci-box", path="/w/1", kind="scratch")
    first = ws.place(conn, task_id=owner, **at)
    assert ws.current(conn, guest).state == "placeholder"
    assert ws.place(conn, task_id=guest, run_id=9, **at) == first
    moved = ws.move(conn, first, host="msa2-1", path="/w/1")
    now = ws.current(conn, guest)
    assert (now.id, now.owner_task_id, now.host, now.holder_run_id, now.source_id) == (moved, owner, "msa2-1", 9, first)
    with pytest.raises(LookupError):
        ws.move(conn, first, host="x", path="/y")
    assert ws.set_state(conn, moved, "gone") and ws.current(conn, owner) is None


def test_a_d3_read_without_its_table_raises(home):
    from hermes_cli import kanban_run_workers as rw
    from hermes_cli import kanban_wakes as kw
    from hermes_cli import kanban_workspaces as ws
    from hermes_cli.kanban_records import RecordsAbsent

    db = kb.init_db()
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title="t")
    rec.make_legacy(db)
    conn = sqlite3.connect(db)
    for read in (lambda: rw.for_run(conn, 1), lambda: ws.current(conn, tid), lambda: kw.open_for(conn),
                 lambda: kw.attempts(conn, task_id=tid, trigger="x")):
        with pytest.raises(RecordsAbsent):
            read()


def test_a_board_keeps_one_id_and_a_ref_names_its_file(home):
    from hermes_cli import kanban_board_ref as br

    kb.init_db()
    kb.create_board("side")
    refs = {r.slug: r for r in br.each()}
    assert set(refs) == {"default", "side"} and refs["default"].board_id != refs["side"].board_id
    kb.init_db(board="side")
    assert br.resolve("side") == refs["side"]
    assert refs["side"].db_path == kb.kanban_db_path("side") and refs["side"].state_dir == kb.board_dir("side")
    with pytest.raises(br.BoardNotFound):
        br.resolve("nowhere")


def test_a_file_no_board_owns_gets_no_id(home, tmp_path):
    kb.init_db(tmp_path / "copy.db")
    assert sqlite3.connect(tmp_path / "copy.db").execute("SELECT COUNT(*) FROM board_identity").fetchone()[0] == 0
