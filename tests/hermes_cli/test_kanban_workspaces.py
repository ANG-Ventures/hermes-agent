"""``workspaces`` (ontology D3, slice D3-05): which host holds a card's directory, as a row and not as an event replay."""
from __future__ import annotations

import itertools
import runpy
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_carry_background as rig
from tests.hermes_cli import test_kanban_linear_transport as wire
from hermes_cli import kanban_carry_background as kcb
from hermes_cli import kanban_continuation as kcont
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_survivor as ks
from hermes_cli import kanban_worker_hosts as kwh
from hermes_cli import kanban_workspaces as kws

POOL, OTHER = "pool-a", "pool-b"
kanban_home, board, loop = rig.kanban_home, rig.board, rig.loop   # fixtures: a pool host on loopback, real rsync


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    kws._SAID.clear()
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _card(conn, tmp_path, name="alpha"):
    tid = kb.create_task(conn, title=f"{name} card", body="synthetic fixture note", assignee="worker")
    path = str(tmp_path / name)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (path, tid))
    return tid, path


def _run(conn, tid, host):
    """One run on ``host`` (None: the Studio), from its claim to its end, with the events a real one leaves."""
    assert kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    assert kcont.record_placement(conn, tid, run_id, host)
    with kb.write_txn(conn):
        if host:
            kb._append_event(conn, tid, "worker_allocated", {"host": host}, run_id=run_id)
        kb._append_event(conn, tid, "spawned", {"pid": 1}, run_id=run_id)
        kb._end_run(conn, tid, status="blocked", outcome="blocked")
        conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL WHERE id = ?", (tid,))
    return run_id


def _carry(conn, tid, path, host=POOL):
    with kb.write_txn(conn):
        kws.carried(conn, tid, None, host, path)
        kb._append_event(conn, tid, kwh.CARRIED_EVENT, {"host": host, "workspace": path, "path": path})


def _rows(conn, tid):
    return [(w.host, w.path, w.state) for w in kws._own(conn, tid)]


def _mismatches(caplog):
    return [r.getMessage() for r in caplog.records if "record_mismatch" in r.getMessage()]


def _forget(conn, *kinds):
    with kb.write_txn(conn):
        conn.execute(f"DELETE FROM task_events WHERE kind IN ({', '.join('?' * len(kinds))})", kinds)


# --- custody without the events -------------------------------------------------------------------

def test_custody_is_answered_after_the_carry_event_is_gone(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    _carry(conn, tid, path)
    _run(conn, tid, POOL)
    other, _ = _card(conn, tmp_path, "beta")
    _forget(conn, kwh.CARRIED_EVENT, "worker_allocated")
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    assert kbd._unplanned_routes(conn, [row], {})[tid] == ("wait", "pool_unavailable")
    assert kwh.carried_host(conn, tid, path) == POOL
    assert kwh.carried_host(conn, tid, "/somewhere/else") is None
    assert kwh.carry_path_shared(conn, other, path)
    assert kbw.bind_host(conn, tid) == POOL
    rec.switch(home, workspaces="off")
    assert kwh.carried_host(conn, tid, path) is None and kbw.bind_host(conn, tid) is None   # today's fault


def test_a_drop_and_a_transfer_are_answered_after_their_events_are_gone(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    dropped, path = _card(conn, tmp_path)
    _run(conn, dropped, None)
    _run(conn, dropped, POOL)
    assert kcont.remote_run_host(conn, dropped) is None   # real work is at this path on the Studio
    assert kcont.drop_origin(conn, dropped, actor="op", files=[])
    _run(conn, dropped, POOL)
    parent, given = _card(conn, tmp_path, "beta")
    _run(conn, parent, None)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    _forget(conn, "origin_dropped", "workspace_transferred", "continues")
    assert kcont.remote_run_host(conn, dropped) == POOL
    assert kcont._ran_on_studio_at_current_path(conn, child)
    assert not kcont._ran_on_studio_at_current_path(conn, parent)
    assert (POOL, path, "held") in _rows(conn, dropped)   # the files left behind keep their row
    now = kws.current(conn, child)
    assert (now.owner_task_id, now.host, now.path) == (child, "studio", given)


@pytest.mark.parametrize("fault, starts_on", [("DELETE FROM task_events WHERE kind = 'workspace_carried'", ["ace-ai"]),
                                              ("DROP TABLE workspaces", [])])
def test_the_dispatcher_reruns_a_carried_card_only_where_its_files_are(board, loop, fault, starts_on):
    with open(board / "config.yaml", "a", encoding="utf-8") as f:
        f.write("records:\n  workspaces: 'on'\n")
    with kb.connect_closing() as conn:
        tid, path = rig._card(conn)
        rig._carry_until_claimed(conn, tid)
        assert _rows(conn, tid)[0] == ("studio", str(path), "moved")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL WHERE id = ?", (tid,))
            conn.execute(fault)
        copies = [c for c in loop.calls if c[0] == "rsync"]
        _res, spawned = rig._tick_full(conn, defer_pool_clone=True)
    assert [h for t, h in spawned if t == tid] == starts_on   # never the Studio, whose copy is stale
    assert [c for c in loop.calls if c[0] == "rsync"] == copies


# --- the store ------------------------------------------------------------------------------------

def test_two_moves_of_one_workspace_have_one_winner(conn, tmp_path):
    tid, path = _card(conn, tmp_path)
    ws = kws.place(conn, task_id=tid, host="studio", path=path, kind="scratch")
    both_read, results = threading.Barrier(2), []

    def mover(host):
        with kb.connect_closing() as c:
            assert kws.current(c, tid).id == ws
            both_read.wait()
            try:
                results.append(kws.move(c, ws, host=host, path=path))
            except LookupError:
                results.append(None)
    threads = [threading.Thread(target=mover, args=(h,)) for h in (POOL, OTHER)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (won,) = [r for r in results if r]
    assert len(results) == 2 and kws.current(conn, tid).id == won
    assert conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 2
    assert not kws.set_state(conn, ws, "live")   # a moved row does not come back


def test_a_move_onto_an_occupied_place_changes_nothing(conn, tmp_path):
    tid, path = _card(conn, tmp_path)
    ws = kws.place(conn, task_id=tid, host="studio", path=path, kind="scratch")
    kws.place(conn, task_id="t_x", host=POOL, path=path, kind="scratch")
    with pytest.raises(sqlite3.IntegrityError):
        kws.move(conn, ws, host=POOL, path=path)
    assert _rows(conn, tid) == [("studio", path, "placeholder")]


@pytest.mark.parametrize("ran, back", [(True, "live"), (False, "placeholder")])
def test_a_carry_given_up_leaves_the_files_on_the_studio(home, conn, tmp_path, ran, back):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    if ran:
        _run(conn, tid, None)
    with kb.write_txn(conn):
        kcb.append_event(conn, tid, kcb.STARTED_EVENT, {"host": POOL, "path": path})
    assert _rows(conn, tid) == [("studio", path, "carrying")]
    with kb.write_txn(conn):
        kcb.append_event(conn, tid, kcb.FAILED_EVENT, {"host": POOL, "path": path})
    assert _rows(conn, tid) == [("studio", path, back)] and kwh.carried_host(conn, tid, path) is None


def test_two_cards_in_one_directory_share_the_first_card_s_row(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    first, path = _card(conn, tmp_path)
    second, _ = _card(conn, tmp_path)
    _run(conn, first, POOL)
    run_id = _run(conn, second, POOL)
    a, b = kws.current(conn, first), kws.current(conn, second)
    assert a == b and a.owner_task_id == first and a.holder_run_id == run_id
    reader = kb.create_task(conn, title="reader", assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_of = ? WHERE id = ?", (first, reader))
    assert kws.current(conn, reader) == a


# --- the switch -----------------------------------------------------------------------------------

def _story(conn, tmp_path):
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    with kb.write_txn(conn):
        kcb.append_event(conn, tid, kcb.STARTED_EVENT, {"host": POOL, "path": path})
    _carry(conn, tid, path)
    _run(conn, tid, POOL)
    ks._hold(conn, tid, "kept")
    kwh.carried_host(conn, tid, path), kbw.bind_host(conn, tid), kwh.carry_path_shared(conn, tid, path)
    kcont.remote_run_host(conn, tid)
    kcont.drop_origin(conn, tid, actor="op", files=[])
    fresh = kb.get_task(conn, tid).workspace_path
    kwh.carried_host(conn, tid, fresh), kcont._ran_on_studio_at_current_path(conn, tid)
    child = kb.create_task(conn, title="child", assignee="worker", continues=tid)
    kcont._ran_on_studio_at_current_path(conn, child)
    return tid


def test_off_writes_no_row_and_reads_none(home, conn, tmp_path):
    rec.switch(home, workspaces="off")
    conn.execute("DROP TABLE workspaces")   # any use of it would raise
    _story(conn, tmp_path)


def test_a_shadow_carry_and_drop_agree_with_the_events(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="shadow")
    tid = _story(conn, tmp_path)
    assert _rows(conn, tid) and _mismatches(caplog) == [] and "failed in shadow" not in caplog.text


def test_shadow_answers_from_the_events_and_says_once_that_a_row_differs(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="shadow")
    tid, path = _card(conn, tmp_path)
    _carry(conn, tid, path)
    with kb.write_txn(conn):
        conn.execute("UPDATE workspaces SET host = ? WHERE host = ?", (OTHER, POOL))
    assert [kwh.carried_host(conn, tid, path) for _ in range(3)] == [POOL] * 3
    assert _mismatches(caplog) == [f"record_mismatch name=workspaces key={tid} field=carried_host "
                                   f"old='{POOL}' new='{OTHER}'"]


def test_a_failed_row_costs_shadow_nothing_and_fails_the_write_in_on(home, conn, tmp_path, monkeypatch, caplog):
    def boom(*a, **kw):
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(kws, "_insert", boom)
    rec.switch(home, workspaces="shadow")
    tid, _ = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    assert "failed in shadow" in caplog.text and kb.get_task(conn, tid)
    rec.switch(home, workspaces="on")
    tid, _ = _card(conn, tmp_path, "beta")
    assert kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    with pytest.raises(sqlite3.OperationalError):
        kcont.record_placement(conn, tid, run_id, POOL)
    assert conn.execute("SELECT host FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0] is None


def test_an_unreadable_table_holds_the_workspace(home, conn, tmp_path):
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    rec.switch(home, workspaces="on")
    conn.execute("DROP TABLE workspaces")
    assert kwh.carried_host(conn, tid, path) == kws.UNREADABLE_HOST
    assert kwh.carry_path_shared(conn, tid, path)
    assert kcont.remote_run_host(conn, tid) is None   # the stranded refusal stays; no fresh placeholder
    with pytest.raises(kr.RecordsUnreadable):
        kws.current(conn, tid)


def test_a_run_that_no_worker_started_in_binds_nothing(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, _ = _card(conn, tmp_path)
    run_id = _run(conn, tid, POOL)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET no_worker_class = 'door' WHERE id = ?", (run_id,))
    assert kbw.bind_host(conn, tid) is None


def test_a_run_from_before_hosts_were_recorded_is_answered_by_its_event(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, _ = _card(conn, tmp_path)
    run_id = _run(conn, tid, POOL)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET host = NULL WHERE id = ?", (run_id,))
    assert kbw.bind_host(conn, tid) == POOL


# --- cards from before the switch -----------------------------------------------------------------

def test_backfill_writes_open_cards_once_and_lists_what_it_cannot_place(home, conn, tmp_path):
    carried, path = _card(conn, tmp_path)
    _run(conn, carried, None)
    _carry(conn, carried, path)
    _run(conn, carried, POOL)
    lost, _ = _card(conn, tmp_path, "beta")
    with kb.write_txn(conn):
        kb._append_event(conn, lost, "continues", {"parent": "t_gone"})
    done, _ = _card(conn, tmp_path, "gamma")
    _run(conn, done, POOL)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (done,))
    rec.switch(home, workspaces="shadow")
    dry = kws.backfill(conn, apply=False)
    assert conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 0
    assert kws.backfill(conn, apply=True) == dry
    assert [len(dry[k]) for k in ("written", "repaired", "unplaced")] == [1, 0, 1]
    assert lost in dry["unplaced"][0] and _rows(conn, lost) == _rows(conn, done) == []
    assert _rows(conn, carried) == [("studio", path, "moved"), (POOL, path, "live")]
    assert kws.differences(conn, carried) == []
    again = kws.backfill(conn, apply=True)
    assert again["kept"] == [carried] and not again["written"]


def test_a_card_first_met_by_a_writer_keeps_its_history(home, conn, tmp_path):
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    _carry(conn, tid, path)
    rec.switch(home, workspaces="on")
    _run(conn, tid, POOL)
    assert kws.carried_to(conn, tid, path) == POOL and kws.ran_on_studio(conn, tid) is True


def test_a_card_with_a_broken_chain_gets_no_row_that_hides_the_studio(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, _ = _card(conn, tmp_path)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "continues", {"parent": "t_gone"})
    _run(conn, tid, POOL)
    assert _rows(conn, tid) == [] and kcont.remote_run_host(conn, tid) is None


def test_backfill_adds_a_carry_that_was_made_in_off(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    rec.switch(home, workspaces="off")
    _carry(conn, tid, path)
    rec.switch(home, workspaces="on")
    assert kwh.carried_host(conn, tid, path) is None   # why the backfill is run after a time in off
    assert len(kws.backfill(conn, apply=True)["repaired"]) == 1
    assert kwh.carried_host(conn, tid, path) == POOL
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "live")]


def test_a_repair_keeps_the_custody_whose_events_are_gone(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, old = _card(conn, tmp_path)
    other, _ = _card(conn, tmp_path, "beta")
    _run(conn, tid, None)
    _carry(conn, tid, old)
    _run(conn, tid, POOL)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    _forget(conn, kwh.CARRIED_EVENT)
    fresh = kb.get_task(conn, tid).workspace_path
    rec.switch(home, workspaces="off")
    _carry(conn, tid, fresh, OTHER)
    rec.switch(home, workspaces="on")
    assert len(kws.backfill(conn, apply=True)["repaired"]) == 1
    assert kwh.carried_host(conn, tid, fresh) == OTHER and kwh.carry_path_shared(conn, other, old)
    _forget(conn, kwh.CARRIED_EVENT)   # events that say nothing do not overturn a row
    assert kws.backfill(conn, apply=True)["repaired"] == []
    assert kwh.carried_host(conn, tid, fresh) == OTHER


@pytest.mark.parametrize("host", [POOL, None])
def test_backfill_adds_a_run_that_was_placed_in_off(home, conn, tmp_path, host):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    if host is None:
        _run(conn, tid, POOL)
    rec.switch(home, workspaces="off")
    run_id = _run(conn, tid, host)
    rec.switch(home, workspaces="shadow")
    assert len(kws.backfill(conn, apply=True)["repaired"]) == 1
    now = kws.current(conn, tid)
    assert (now.host, now.path, now.holder_run_id) == (host or "studio", path, run_id)
    assert kws.backfill(conn, apply=True)["repaired"] == []


def test_backfill_puts_a_studio_run_made_in_off_before_its_carry(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    kws.place(conn, task_id=tid, host="studio", path=path, kind="scratch")
    rec.switch(home, workspaces="off")
    _run(conn, tid, None)
    rec.switch(home, workspaces="on")
    _carry(conn, tid, path)
    run_id = _run(conn, tid, POOL)
    assert not kws.ran_on_studio(conn, tid)
    assert len(kws.backfill(conn, apply=True)["repaired"]) == 1
    now = kws.current(conn, tid)
    assert kws.ran_on_studio(conn, tid) and kws._at(conn, "studio", path) is None
    assert (now.host, now.holder_run_id) == (POOL, run_id) and kwh.carried_host(conn, tid, path) == POOL


def test_backfill_gives_a_child_the_directory_it_took_over_in_off(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path = _card(conn, tmp_path)
    _run(conn, parent, POOL)
    rec.switch(home, workspaces="off")
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    rec.switch(home, workspaces="shadow")
    kws.backfill(conn, apply=True)
    now = kws.current(conn, child)
    assert (now.owner_task_id, now.host, now.path) == (child, POOL, path)


def test_backfill_of_a_second_card_keeps_the_newer_holder_of_a_shared_directory(home, conn, tmp_path):
    rec.switch(home, workspaces="off")
    first, _ = _card(conn, tmp_path)
    second, _ = _card(conn, tmp_path)
    _run(conn, second, None)
    rec.switch(home, workspaces="on")
    _run(conn, first, POOL)
    newest = _run(conn, first, None)
    reader = kb.create_task(conn, title="reader", assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_of = ? WHERE id = ?", (first, reader))
    kws.backfill(conn, apply=True)
    now = kws.current(conn, reader)
    assert (now.host, now.holder_run_id) == ("studio", newest)


def test_the_same_path_on_another_host_is_another_card_s_directory(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    first, path = _card(conn, tmp_path)
    second, _ = _card(conn, tmp_path)
    _run(conn, second, OTHER)
    kws.set_state(conn, kws.current(conn, second).id, "gone")
    _run(conn, first, POOL)
    assert kws.current(conn, second) is None
    ks._hold(conn, second, "kept")
    assert _rows(conn, first) == [(POOL, path, "live")]
    assert _rows(conn, second) == [(OTHER, path, "gone"), (OTHER, path, "held")]


def test_backfill_leaves_the_files_of_a_dropped_card_to_it(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    first, path = _card(conn, tmp_path)
    _run(conn, first, POOL)
    assert kcont.drop_origin(conn, first, actor="op", files=[])
    before = _rows(conn, first)
    second, _ = _card(conn, tmp_path)
    rec.switch(home, workspaces="off")
    _run(conn, second, OTHER)
    rec.switch(home, workspaces="on")
    kws.backfill(conn, apply=True)
    assert (POOL, path, "held") in before and _rows(conn, first) == before
    assert _rows(conn, second) == [(OTHER, path, "live")]


def test_backfill_follows_a_directory_given_twice_in_off(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path = _card(conn, tmp_path)
    _run(conn, parent, POOL)
    rec.switch(home, workspaces="off")
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    last = kb.create_task(conn, title="last", assignee="worker", continues=child)
    rec.switch(home, workspaces="on")
    kws.backfill(conn, apply=True)
    assert _rows(conn, last) == [(POOL, path, "live")] and _rows(conn, parent)[0] == (POOL, path, "moved")


@pytest.mark.parametrize("prune", [False, True])
def test_a_studio_run_of_another_card_at_the_same_path_is_not_this_card_s(home, conn, tmp_path, prune):
    rec.switch(home, workspaces="on")
    first, _ = _card(conn, tmp_path)
    second, _ = _card(conn, tmp_path)
    _run(conn, first, None)
    _run(conn, second, POOL)
    if prune:
        _forget(conn, "worker_allocated", "spawned")
    assert kcont._ran_on_studio_at_current_path(conn, first)
    assert not kcont._ran_on_studio_at_current_path(conn, second)
    assert kcont.remote_run_host(conn, second) == POOL
    _run(conn, second, None)   # now it did, in the directory whose row the first card owns
    assert kcont._ran_on_studio_at_current_path(conn, second)


def test_a_reader_s_studio_run_is_not_the_owner_s(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="shadow")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    reader = kb.create_task(conn, title="reader", assignee="worker", workspace_of=tid)
    _run(conn, reader, None)
    assert kws.differences(conn, tid) == [] and kws.ran_on_studio(conn, tid) is kws.NOT_RECORDED
    _run(conn, tid, None)
    assert kws.ran_on_studio(conn, tid) is True and not _mismatches(caplog)


def test_a_child_of_a_carried_card_keeps_its_studio_history(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path = _card(conn, tmp_path)
    _run(conn, parent, None)
    _carry(conn, parent, path)
    _run(conn, parent, POOL)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    _forget(conn, "workspace_transferred", "continues")
    assert kws.ran_on_studio(conn, child) is True


@pytest.mark.parametrize("dropped_in", ["off", "shadow", "on"])
def test_a_reader_of_a_dropped_card_stays_where_the_files_are(home, conn, tmp_path, caplog, dropped_in):
    """A drop moves the card, not the cards that already read its old directory: that is on the last run's host."""
    rec.switch(home, workspaces=dropped_in)
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    reader = kb.create_task(conn, title="reader", assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_of = ?, workspace_path = ? WHERE id = ?", (tid, path, reader))
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    for mode in ("off", "shadow", "on"):
        rec.switch(home, workspaces=mode)
        assert kbw.resolve_bind(conn, reader) == (tid, POOL), mode
    _run(conn, tid, OTHER)   # in its fresh directory
    fresh = kb.get_task(conn, tid).workspace_path
    ready = [r for r in conn.execute("SELECT * FROM tasks") if r["id"] == reader]
    for mode in ("off", "shadow", "on"):
        rec.switch(home, workspaces=mode)
        assert kbw.resolve_bind(conn, reader) == (tid, POOL), mode
        assert kbd._workspace_binds(conn, ready)[reader][2] == POOL, mode
        assert kbw.resolve_bind(conn, tid) == (tid, OTHER), mode
    assert not _mismatches(caplog)
    with kb.write_txn(conn):   # the reader's own path changed: it follows its owner again
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (fresh, reader))
    assert kbw.resolve_bind(conn, reader) == (tid, OTHER)


@pytest.mark.parametrize("child_runs", [False, True])
def test_a_reader_of_a_directory_given_away_stays_with_it(home, conn, tmp_path, caplog, child_runs):
    rec.switch(home, workspaces="shadow")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    reader = kb.create_task(conn, title="reader", assignee="worker", workspace_of=tid)
    child = kb.create_task(conn, title="child", assignee="worker", continues=tid)
    if child_runs:
        _run(conn, child, POOL)
    _run(conn, tid, OTHER)
    for mode in ("off", "shadow", "on"):
        rec.switch(home, workspaces=mode)
        assert kbw.resolve_bind(conn, reader) == (tid, POOL), mode
        assert kws.differences(conn, reader) == []
    assert not _mismatches(caplog)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_reader_made_after_the_drop_is_bound_to_the_fresh_directory(home, conn, tmp_path, caplog, mode):
    rec.switch(home, workspaces=mode)
    tid, _ = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    reader = kb.create_task(conn, title="reader", assignee="worker", workspace_of=tid)
    assert kbw.resolve_bind(conn, reader) == (tid, None)   # the dropped host never had this path
    _run(conn, reader, None)   # a reader's run there says nothing about the owner's
    assert kbw.resolve_bind(conn, reader) == (tid, None)
    assert not _mismatches(caplog)


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("last_run_in", ["shadow", "off"])
def test_backfill_replays_a_drop_that_was_made_in_off(home, conn, tmp_path, recorded, last_run_in):
    rec.switch(home, workspaces="shadow" if recorded else "off")
    tid, path = _card(conn, tmp_path)
    run_id = _run(conn, tid, POOL)
    if last_run_in == "off":
        rec.switch(home, workspaces="off")
        run_id = _run(conn, tid, POOL)
    rec.switch(home, workspaces="off")
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    fresh = kb.get_task(conn, tid).workspace_path
    rec.switch(home, workspaces="shadow")
    dry = kws.backfill(conn, apply=False)
    assert kws.backfill(conn, apply=True) == dry and len(dry["repaired" if recorded else "written"]) == 1
    assert _rows(conn, tid) == [(POOL, path, "held"), ("studio", fresh, "placeholder")]
    assert kws._own(conn, tid)[0].holder_run_id == run_id
    assert kws.backfill(conn, apply=True)["kept"] == [tid] and kws.differences(conn, tid) == []
    rec.switch(home, workspaces="on")
    _forget(conn, "origin_dropped", "worker_allocated")
    assert kbw.bind_host(conn, tid) is None and kws.current(conn, tid).path == fresh
    assert kbw.bind_host(conn, tid, path) == POOL
    _run(conn, tid, OTHER)
    assert kbw.bind_host(conn, tid) == OTHER


def test_backfill_leaves_a_dropped_directory_live_that_a_reader_works_in(home, conn, tmp_path):
    rec.switch(home, workspaces="shadow")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, POOL)
    reader = kb.create_task(conn, title="reader", assignee="worker", workspace_of=tid)
    rec.switch(home, workspaces="off")
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    rec.switch(home, workspaces="on")
    kws.backfill(conn, apply=True)
    _run(conn, reader, POOL)
    before = _rows(conn, tid)
    assert (POOL, path, "live") in before
    assert not kws.backfill(conn, apply=True)["repaired"] and _rows(conn, tid) == before


@pytest.mark.parametrize("carried", [False, True])
def test_a_card_whose_path_changed_after_a_studio_run_logs_no_mismatch(home, conn, tmp_path, caplog, carried):
    """A worktree card ported to a pool host; a carried card whose workspace was reset."""
    rec.switch(home, workspaces="shadow")
    tid, path = _card(conn, tmp_path)
    _run(conn, tid, None)
    if carried:
        _carry(conn, tid, path)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(tmp_path / "ported"), tid))
    _run(conn, tid, POOL)
    for mode in ("off", "shadow", "on"):
        rec.switch(home, workspaces=mode)
        assert kcont._ran_on_studio_at_current_path(conn, tid), mode
    assert not _mismatches(caplog)


def test_the_command_refuses_to_backfill_in_off(home, conn, capsys):
    assert kws.main(["backfill", "--apply"]) == 2
    assert kws.main(["backfill"]) == 0 and kws.main(["compare"]) == 0
    assert "dry run:" in capsys.readouterr().out


def test_compare_run_as_a_command_counts_no_difference_where_nothing_is_recorded(home, conn, tmp_path, monkeypatch, capsys):
    tid, _ = _card(conn, tmp_path)
    run_id = _run(conn, tid, None)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET host = NULL WHERE id = ?", (run_id,))
    monkeypatch.setattr(sys, "argv", ["kanban_workspaces", "compare"])
    with pytest.raises(SystemExit) as end:
        runpy.run_module("hermes_cli.kanban_workspaces", run_name="__main__")
    assert end.value.code == 0 and "differences=0" in capsys.readouterr().out


def test_a_board_rebuilt_from_linear_has_none_recorded(home, tmp_path, monkeypatch):
    rec.switch(home, workspaces="on")
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()

    def enrolled(name):
        kb.init_db(home / name)
        conn = kb.connect(home / name)
        transport = wire._transport(conn, fake)
        e = cap.enrollment(conn)
        return conn, transport, lin.InEnrollment(e.namespace, e.enrollment_id,
                                                 intake.Enrollment(wire.NS, wire.ORG, wire.TEAM))
    a, transport, _enr = enrolled("a.db")
    tid, path = _card(a, tmp_path)
    _run(a, tid, POOL)
    assert _rows(a, tid) == [(POOL, path, "live")]
    lo.flush(a, tid, transport)
    fake.person_edit(wire._rid(a, "card", tid))
    b, transport, enr = enrolled("b.db")
    lin.rebuild(b, enr, transport)
    (card,) = kb.list_tasks(b, include_archived=True)
    assert "alpha card" in card.title and b.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 0
    assert kws.current(b, card.id) is None and kws.carried_to(b, card.id, path) is kws.NOT_RECORDED
    a.close()
    b.close()


# --- the custody of a closed card -----------------------------------------------------------------

def _close(conn, tid):
    with kb.write_txn(conn):   # what a completion leaves: no origin host
        conn.execute("UPDATE tasks SET status = 'done', origin_host = NULL WHERE id = ?", (tid,))


def _carried_card(conn, tmp_path, name="alpha"):
    tid, path = _card(conn, tmp_path, name)
    _run(conn, tid, None)
    _carry(conn, tid, path)
    return tid, path, _run(conn, tid, POOL)


# ``carry_shared`` and not ``carry_path_shared``: while the closed card's own row names the path, that alone answers.
def _fallbacks(caplog):
    return [r.getMessage() for r in caplog.records if "record_fallback" in r.getMessage()]


def test_a_closed_card_s_carry_is_in_the_record_after_a_backfill(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="off")
    tid, path, run_id = _carried_card(conn, tmp_path)
    _close(conn, tid)
    asker, _ = _card(conn, tmp_path, "beta")
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path) and kws.carry_shared(conn, asker, path)
    assert _fallbacks(caplog) == [f"record_fallback name=workspaces key={asker} field=carry_path_shared path={path} "
                                  f"carried_by={tid}"] * 2   # each time
    dry = kws.backfill(conn, apply=False)
    assert _rows(conn, tid) == [] and len(dry["written"]) == 1 and not dry["undecided"]
    assert kws.backfill(conn, apply=True) == dry
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "live")]
    assert kws._own(conn, tid)[1].holder_run_id == run_id
    caplog.clear()
    _forget(conn, kwh.CARRIED_EVENT)
    assert kws.carry_shared(conn, asker, path) and not kws.carry_shared(conn, asker, path + "x")
    assert not kws.carry_shared(conn, tid, path)   # its own
    assert _fallbacks(caplog) == [] and tid in kws.backfill(conn, apply=True)["kept"]


def test_the_comparison_counts_a_carry_that_only_an_event_tells_of(home, conn, tmp_path, caplog, capsys):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    _close(conn, tid)
    asker, _ = _card(conn, tmp_path, "beta")
    rec.switch(home, workspaces="shadow")
    assert kws.main(["compare"]) == 1
    assert f"differs: {tid} carry_path_shared:{path} old=True new=not recorded" in capsys.readouterr().out
    assert kws.carry_shared(conn, asker, path)
    assert _mismatches(caplog) == [f"record_mismatch name=workspaces key={asker} field=carry_path_shared old=True "
                                   "new=not recorded"]
    caplog.clear()
    assert kws.main(["backfill", "--apply"]) == 0 and kws.main(["compare"]) == 0
    assert "undecided=0" in capsys.readouterr().out
    assert kws.carry_shared(conn, asker, path) and _mismatches(caplog) == []


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_custody_ends_when_the_directory_is_removed_on_its_host(home, conn, tmp_path, monkeypatch, caplog, mode):
    rec.switch(home, workspaces=mode)
    tid, path, _ = _carried_card(conn, tmp_path)
    _close(conn, tid)
    asker, _ = _card(conn, tmp_path, "beta")
    answer = SimpleNamespace(returncode=13, stderr="unpreserved scratch files")
    monkeypatch.setattr(ks.subprocess, "run", lambda *a, **kw: answer)
    host = SimpleNamespace(name=POOL, target="unused", ssh_port=22)
    assert not ks.remove_workspace_dir(conn, tid, path, remote_host=host)
    assert kws.carried_by_another(conn, asker, path)   # refused: the files are there
    answer.returncode = 0
    assert ks.remove_workspace_dir(conn, tid, path, remote_host=host)
    ks._hold(conn, tid, "the Studio's placeholder is kept")
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "gone")]
    assert kws.carry_shared(conn, asker, path) is (mode == "shadow")   # the event does not know
    assert kwh.carried_host(conn, tid, path) == POOL   # opened again, it does not run on the Studio's stale copy
    assert kws.differences(conn, tid) == kws.differences(conn, asker) == []
    assert tid in kws.backfill(conn, apply=True)["kept"] and not _mismatches(caplog) and not _fallbacks(caplog)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
    _run(conn, tid, POOL)
    assert kws.carried_by_another(conn, asker, path)   # there are files again
    assert ks.remove_workspace_dir(conn, tid, path, remote_host=host)
    assert not kws.carried_by_another(conn, asker, path)


def test_a_removal_whose_row_cannot_be_written_still_counts_as_done(home, conn, tmp_path, monkeypatch, caplog):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    conn.execute("DROP TABLE workspaces")
    monkeypatch.setattr(ks.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stderr=""))
    assert ks.remove_workspace_dir(conn, tid, path, remote_host=SimpleNamespace(name=POOL, target="x", ssh_port=22))
    assert "workspaces failed in on" in caplog.text


def test_custody_goes_with_a_directory_that_is_given_away(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path, _ = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    asker, _ = _card(conn, tmp_path, "beta")
    _close(conn, parent)
    _close(conn, child)
    _forget(conn, kwh.CARRIED_EVENT, "workspace_transferred", "continues")
    assert kws.carry_shared(conn, asker, path)
    assert kws.carry_shared(conn, child, path)   # its Studio copy is the stale one
    kws.removed(conn, child, POOL, path)
    assert _rows(conn, child) == [(POOL, path, "gone")] and not kws.carry_shared(conn, asker, path)


def test_a_backfill_leaves_another_card_s_studio_directory_at_the_same_path(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="off")
    tid, path, run_id = _carried_card(conn, tmp_path)
    _close(conn, tid)
    rec.switch(home, workspaces="on")
    other, _ = _card(conn, tmp_path, "beta")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (path, other))
    works = _run(conn, other, None)
    before = kws._own(conn, other)
    assert [(w.host, w.state, w.holder_run_id) for w in before] == [("studio", "live", works)]
    assert not kws.backfill(conn, apply=True)["undecided"]
    assert kws._own(conn, other) == before and kws.current(conn, other).id == before[0].id
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "live")]
    assert kws._own(conn, tid)[1].holder_run_id == run_id
    assert kws.carry_shared(conn, other, path) and not _fallbacks(caplog)
    assert kws.differences(conn, tid) == kws.differences(conn, other) == []
    assert tid in kws.backfill(conn, apply=True)["kept"]


def _one_second(conn):
    """All of it in one second: only the order of the events tells what was first."""
    with kb.write_txn(conn):
        conn.execute("UPDATE workspaces SET updated_at = 1000")
        conn.execute("UPDATE task_events SET created_at = 1000")
        conn.execute("UPDATE task_runs SET started_at = 1000")


@pytest.mark.parametrize("ran_since", [False, True])
def test_a_removed_directory_s_row_does_not_tell_of_a_later_carry(home, conn, tmp_path, caplog, ran_since):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "beta")
    kws.removed(conn, tid, POOL, path)
    assert not kws.carry_shared(conn, asker, path)
    rec.switch(home, workspaces="off")
    _carry(conn, tid, path)
    rec.switch(home, workspaces="on")
    if ran_since:
        _run(conn, tid, POOL)   # a row at that place that no carry led to
    _close(conn, tid)
    _one_second(conn)
    assert (f"carry_path_shared:{path}", True, kws.NOT_RECORDED) in kws.differences(conn, tid)
    assert kws.carry_shared(conn, asker, path) and bool(_fallbacks(caplog)) is not ran_since
    assert len(kws.backfill(conn, apply=True)["repaired"]) == 1
    caplog.clear()
    assert kws.differences(conn, tid) == [] and tid in kws.backfill(conn, apply=True)["kept"]
    assert kws.carry_shared(conn, asker, path) and not _fallbacks(caplog)
    kws.removed(conn, tid, POOL, path)
    assert not kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("cleared", [False, True])
def test_a_removed_directory_s_row_does_not_tell_of_a_later_run(home, conn, tmp_path, caplog, cleared):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "beta")
    kws.removed(conn, tid, POOL, path)
    assert not kws.differences(conn, tid)
    rec.switch(home, workspaces="off")
    _run(conn, tid, POOL)   # the files are there again, and no row says so
    _close(conn, tid)
    _one_second(conn)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (None if cleared else path, tid))
    rec.switch(home, workspaces="on")
    assert kws.differences(conn, tid) and kwh.carry_path_shared(conn, asker, path)
    assert kws.carry_shared(conn, asker, path) and _fallbacks(caplog)
    done = kws.backfill(conn, apply=True)
    assert (len(done["repaired"]), len(done["undecided"])) == ((0, 1) if cleared else (1, 0))
    caplog.clear()
    assert kws.carry_shared(conn, asker, path) and bool(_fallbacks(caplog)) is cleared
    if not cleared:
        assert kws.differences(conn, tid) == []
        kws.removed(conn, tid, POOL, path)
        assert not kws.carry_shared(conn, asker, path) and tid in kws.backfill(conn, apply=True)["kept"]


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_removal_before_the_backfill_is_recorded(home, conn, tmp_path, monkeypatch, mode):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    plain, bare = _card(conn, tmp_path, "gamma")
    _run(conn, plain, POOL)
    _close(conn, tid)
    asker, _ = _card(conn, tmp_path, "beta")
    rec.switch(home, workspaces=mode)
    monkeypatch.setattr(ks.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stderr=""))
    host = SimpleNamespace(name=POOL, target="unused", ssh_port=22)
    assert ks.remove_workspace_dir(conn, tid, path, remote_host=host)
    assert ks.remove_workspace_dir(conn, plain, bare, remote_host=host)
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "gone")] and _rows(conn, plain) == []
    assert tid in kws.backfill(conn, apply=True)["kept"]
    assert not kws.carried_by_another(conn, asker, path) and kws.differences(conn, tid) == []


def test_a_removal_is_recorded_beside_an_older_carry_that_is_undecided(home, conn, tmp_path):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    _carry(conn, tid, path, OTHER)
    _run(conn, tid, OTHER)
    _close(conn, tid)
    asker, _ = _card(conn, tmp_path, "beta")
    rec.switch(home, workspaces="on")
    kws.removed(conn, tid, OTHER, path)
    assert _rows(conn, tid) == [("studio", path, "moved"), (OTHER, path, "gone")]
    assert [c.host for c in kws._own_no_row(conn, tid)] == [POOL]   # those files are still there
    assert not kws.carried_by_another(conn, asker, path) and kws.carry_shared(conn, asker, path)
    assert len(kws.backfill(conn, apply=True)["undecided"]) == 1


@pytest.mark.parametrize("pruned", [False, True])
def test_a_removal_in_the_second_of_the_carry_and_run_before_it_is_told(home, conn, tmp_path, caplog, pruned):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "beta")
    kws.removed(conn, tid, POOL, path)
    _close(conn, tid)
    _one_second(conn)
    if pruned:   # the clock is all there is
        _forget(conn, kws.REMOVED_EVENT)
    assert kws.differences(conn, tid) == [] and tid in kws.backfill(conn, apply=True)["kept"]
    assert not kws.carry_shared(conn, asker, path) and not _fallbacks(caplog)


def test_a_carry_the_events_do_not_settle_is_listed_and_not_written(home, conn, tmp_path, caplog):
    rec.switch(home, workspaces="off")
    moved_on, old, _ = _carried_card(conn, tmp_path)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(tmp_path / "other"), moved_on))
    taken, path, _ = _carried_card(conn, tmp_path, "beta")
    twice, both, _ = _carried_card(conn, tmp_path, "gamma")
    _carry(conn, twice, both, OTHER)
    cleared, was, _ = _carried_card(conn, tmp_path, "epsilon")
    broken, chained, _ = _carried_card(conn, tmp_path, "zeta")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = NULL WHERE id = ?", (cleared,))
        kb._append_event(conn, broken, "continues", {"parent": "t_gone"})
        conn.execute("UPDATE task_runs SET host = ? WHERE task_id = ?", (POOL, broken))   # none on the Studio
    asker, _ = _card(conn, tmp_path, "delta")
    rec.switch(home, workspaces="on")
    kws.place(conn, task_id=cleared, host="studio", path=was, kind="scratch")   # a row that does not tell of the carry
    kws.place(conn, task_id="t_x", host=POOL, path=path, kind="scratch")
    done = kws.backfill(conn, apply=True)
    assert [line.split()[0] for line in done["undecided"]] == sorted([moved_on, taken, twice, cleared, broken], key=kws._cards(conn).index)
    assert "has a row of t_x" in " ".join(done["undecided"]) and _rows(conn, taken) == []
    assert _rows(conn, "t_x") == [(POOL, path, "placeholder")]
    for at in (old, path, both, was, chained):
        assert kws.carry_shared(conn, asker, at)
    assert len(_fallbacks(caplog)) == 4   # the newer carry of the third card has its row, so its path is held
    assert kws.backfill(conn, apply=True)["undecided"] == done["undecided"]


def _all_rows(conn, *without):
    return [w for w in kws._select(conn, "ORDER BY id", ()) if w.owner_task_id not in without]


def _works_at(conn, tmp_path, path, host, name="beta"):
    """Another card that has worked in its own directory at the same path on ``host``."""
    tid, _ = _card(conn, tmp_path, name)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (path, tid))
    _run(conn, tid, host)
    return tid


@pytest.mark.parametrize("state", ["live", "held"])
def test_a_removal_leaves_another_card_s_row_on_another_host(home, conn, tmp_path, state):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    other = _works_at(conn, tmp_path, path, OTHER)
    kws.set_state(conn, kws._own(conn, other)[0].id, state)
    rec.switch(home, workspaces="off")
    _carry(conn, tid, path, OTHER)   # told by its event only
    rec.switch(home, workspaces="on")
    before = kws._own(conn, other)
    kws.removed(conn, tid, POOL, path)
    assert kws._own(conn, other) == before and before[0].state == state
    assert _rows(conn, tid) == [("studio", path, "moved"), (POOL, path, "gone")]
    kws.removed(conn, tid, OTHER, path)   # the row there is of a card that gave it nothing
    assert kws._own(conn, other) == before


@pytest.mark.parametrize("leaves_by", ["drop", "transfer", "update"])
def test_a_run_after_the_removal_counts_when_the_directory_was_given_away(home, conn, tmp_path, leaves_by):
    rec.switch(home, workspaces="on")
    parent, path, _ = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    kws.removed(conn, child, POOL, path)
    asker, _ = _card(conn, tmp_path, "gamma")
    _run(conn, parent, POOL)   # in its fresh directory: says nothing of the one that was removed
    assert not kws.carry_shared(conn, asker, path)
    rec.switch(home, workspaces="off")
    _run(conn, child, POOL)   # the files are there again
    if leaves_by == "drop":
        assert kcont.drop_origin(conn, child, actor="op", files=[])
    elif leaves_by == "transfer":
        kb.create_task(conn, title="last", assignee="worker", continues=child)
    else:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET origin_host = NULL, workspace_path = '/elsewhere' WHERE id = ?", (child,))
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kws.carry_shared(conn, asker, path)


def test_a_backfill_does_not_bring_back_a_directory_that_was_used_in_off_before_its_removal(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="off")
    _run(conn, tid, POOL)
    rec.switch(home, workspaces="on")
    kws.removed(conn, tid, POOL, path)
    assert tid in kws.backfill(conn, apply=True)["kept"] and not kws.carry_shared(conn, asker, path)


def test_a_giver_opened_again_without_its_directory_still_leads_to_the_taker_s_files(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path, _ = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    kws.removed(conn, child, POOL, path)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="off")
    ran = _run(conn, child, POOL)
    assert kcont.drop_origin(conn, child, actor="op", files=[])
    _close(conn, parent)
    fresh = Path(kb.get_task(conn, parent).workspace_path)
    if fresh.exists():
        fresh.rmdir()
    assert kb.reopen_task(conn, parent, actor="op", reason="again")[0]
    assert kb.get_task(conn, parent).workspace_path is None
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path) and kws.last_run_at(conn, parent, path) == (True, ran)
    kws.backfill(conn, apply=True)
    assert kws.carry_shared(conn, asker, path)


def test_a_removal_leaves_the_giver_s_row_on_another_host(home, conn, tmp_path):
    rec.switch(home, workspaces="on")
    parent, path = _card(conn, tmp_path)
    _run(conn, parent, POOL)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="off")
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    _carry(conn, child, path, OTHER)
    rec.switch(home, workspaces="on")
    before = kws._own(conn, parent)
    kws.removed(conn, child, OTHER, path)
    assert kws._own(conn, parent) == before and before[0].state == "live"
    assert _rows(conn, child) == [("studio", path, "moved"), (OTHER, path, "gone")]
    assert not kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)   # this one goes by the transfer, on every host
    assert (POOL, path, "live") in _rows(conn, child) and (OTHER, path, "live") not in _rows(conn, child)
    assert not kws.backfill(conn, apply=True)["repaired"]


@pytest.mark.parametrize("dropped_in", ["on", "off"])
def test_a_backfill_does_not_bring_back_a_dropped_directory_that_was_removed(home, conn, tmp_path, dropped_in):
    rec.switch(home, workspaces="on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="off")
    _run(conn, tid, POOL)
    rec.switch(home, workspaces=dropped_in)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    rec.switch(home, workspaces="on")
    kws.removed(conn, tid, POOL, path)
    for _ in range(2):
        assert not kws.carry_shared(conn, asker, path)
        assert not [r for r in _rows(conn, tid) if r[1] == path and r[2] not in ("moved", "gone")]
        kws.backfill(conn, apply=True)


@pytest.mark.parametrize("why", ["taken", "dropped", "given", "older", "broken"])
def test_the_removal_ends_a_carry_that_the_backfill_lists_as_undecided(home, conn, tmp_path, why):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    remover, other = tid, None
    if why == "taken":
        other = _works_at(conn, tmp_path, path, POOL)
    elif why == "dropped":
        assert kcont.drop_origin(conn, tid, actor="op", files=[])
    elif why == "given":
        remover = kb.create_task(conn, title="child", assignee="worker", continues=tid)
    elif why == "older":
        _carry(conn, tid, path, OTHER)
    else:
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "continues", {"parent": "t_gone"})
            conn.execute("UPDATE task_runs SET host = ? WHERE task_id = ?", (POOL, tid))
    rec.switch(home, workspaces="on")
    if other:
        kws._seed(conn, kws.replay(conn, other))
    theirs = kws._own(conn, other)

    def listed():
        return [x for x in kws.backfill(conn, apply=False)["undecided"] if f"{tid} carried={POOL}" in x]
    assert listed() and kws.carry_shared(conn, asker, path)
    kws.removed(conn, remover, POOL, path)
    assert not listed() and kws._own(conn, other) == theirs
    assert not [c for c in kws._own_no_row(conn, tid) if c.host == POOL]
    if other:   # held for as long as that card has its row there
        assert kws.carry_shared(conn, asker, path)
        kws.set_state(conn, theirs[0].id, "gone")
    elif why == "older":   # by the newer carry
        kws.removed(conn, tid, OTHER, path)
    assert not kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert not kws.carry_shared(conn, asker, path)
    if why != "dropped":   # that card works elsewhere now
        rec.switch(home, workspaces="off")
        _run(conn, remover, POOL)   # there are files again
        rec.switch(home, workspaces="on")
        assert kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("host", [None, POOL])
def test_a_backfill_does_not_write_the_row_of_a_card_that_shares_the_directory(home, conn, tmp_path, host):
    rec.switch(home, workspaces="on")
    tid, path = _card(conn, tmp_path)
    other = _works_at(conn, tmp_path, path, host)
    rec.switch(home, workspaces="off")
    run_id = _run(conn, tid, host)
    rec.switch(home, workspaces="on")
    before = kws._own(conn, other)
    assert len(kws.backfill(conn, apply=True)["written"]) == 1 and kws._own(conn, other) == before
    assert [(w.state, w.holder_run_id) for w in kws._own(conn, tid)] == [("moved", run_id)]
    assert kws.differences(conn, tid) == [] and tid in kws.backfill(conn, apply=True)["kept"]


def _at_its_path_again(conn, tid, path):
    """The card was opened again without its fresh directory, and its default scratch path is the one it gave away."""
    fresh = Path(kb.get_task(conn, tid).workspace_path)
    if fresh.exists():
        fresh.rmdir()
    _close(conn, tid)
    assert kb.reopen_task(conn, tid, actor="op", reason="again")[0]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (path, tid))


@pytest.mark.parametrize("gives_again", [False, True])
def test_a_giver_back_at_its_old_path_still_leads_to_the_taker_s_files(home, conn, tmp_path, gives_again):
    rec.switch(home, workspaces="on")
    parent, path, ran = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    kws.removed(conn, child, POOL, path)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="off")
    _run(conn, child, POOL)
    assert kcont.drop_origin(conn, child, actor="op", files=[])
    _at_its_path_again(conn, parent, path)
    assert kws.last_run_at(conn, parent, path) == (True, ran)   # its own, as before
    if gives_again:
        kb.create_task(conn, title="second", assignee="worker", continues=parent)
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kws.carry_shared(conn, asker, path)


def test_a_removal_told_by_its_event_alone_does_not_hide_another_card_s_files(home, conn, tmp_path):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="on")
    kws.removed(conn, tid, POOL, path)
    assert not kws.carry_shared(conn, asker, path)
    other = _works_at(conn, tmp_path, path, POOL)
    assert _rows(conn, other) == [(POOL, path, "live")] and kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert _rows(conn, other) == [(POOL, path, "live")] and kws.carry_shared(conn, asker, path)
    kws.removed(conn, other, POOL, path)   # and that ends with its own removal
    assert _rows(conn, other) == [(POOL, path, "gone")] and not kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert not kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("leaves_by", ["drop", "transfer"])
@pytest.mark.parametrize("before", ["nothing", "a removal"])
def test_a_backfill_knows_a_removal_that_only_its_event_tells(home, conn, tmp_path, leaves_by, before):
    rec.switch(home, workspaces="off" if before == "nothing" else "on")
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    if before == "a removal":
        kws.removed(conn, tid, POOL, path)
    rec.switch(home, workspaces="off")
    _run(conn, tid, POOL)
    if leaves_by == "drop":
        assert kcont.drop_origin(conn, tid, actor="op", files=[])
    else:
        tid = kb.create_task(conn, title="child", assignee="worker", continues=tid)
        _run(conn, tid, POOL)
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.removed(conn, tid, POOL, path)
    for _ in range(2):
        assert not kws.carry_shared(conn, asker, path)
        assert kws._at(conn, POOL, path) is None and kws.bound_to(conn, tid, path) != POOL
        kws.backfill(conn, apply=True)
    rec.switch(home, workspaces="off")   # files that came after the removal are not hidden by it
    if leaves_by == "transfer":
        _run(conn, tid, POOL)
        rec.switch(home, workspaces="on")
        kws.backfill(conn, apply=True)
        assert kws._at(conn, POOL, path) and kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("pruned", [False, True])
@pytest.mark.parametrize("carried_in", ["on", "off"])
def test_a_backfill_does_not_bring_back_what_the_taker_removed_when_the_giver_is_back(
        home, conn, tmp_path, carried_in, pruned):
    rec.switch(home, workspaces=carried_in)
    parent, path, _ = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="on")
    kws.removed(conn, child, POOL, path)
    _at_its_path_again(conn, parent, path)
    if pruned:
        if carried_in == "off":
            kws.backfill(conn, apply=True)   # the rows must tell of it from here on
        _forget(conn, kws.REMOVED_EVENT)
    for _ in range(2):
        assert not kws.carry_shared(conn, asker, path) and kws._at(conn, POOL, path) is None
        kws.backfill(conn, apply=True)
    assert parent in kws.backfill(conn, apply=True)["kept"] and not [
        d for d in kws.differences(conn, parent) if d[0] != "ran_on_studio"]   # it did, before it gave the path away
    assert kwh.carried_host(conn, parent, path) == POOL   # as after its own removal: not the Studio's stale copy
    rec.switch(home, workspaces="off")
    ran = _run(conn, parent, POOL)   # there are files again
    if pruned:   # the clock is all there is
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET started_at = started_at + 5 WHERE id = ?", (ran,))
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kws._at(conn, POOL, path) and kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("switch", ["on", "off"])   # from the carry to the removal, and for the run in the fresh one
@pytest.mark.parametrize("ran_on", [POOL, None])
@pytest.mark.parametrize("leaves_by", ["drop", "transfer"])
def test_a_run_in_the_fresh_directory_does_not_bring_the_old_one_back(home, conn, tmp_path, leaves_by, ran_on, switch):
    rec.switch(home, workspaces=switch)
    tid, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    remover = tid
    if leaves_by == "drop":
        assert kcont.drop_origin(conn, tid, actor="op", files=[])
    else:
        remover = kb.create_task(conn, title="child", assignee="worker", continues=tid)
    rec.switch(home, workspaces="on")
    kws.removed(conn, remover, POOL, path)
    rec.switch(home, workspaces=switch)
    _run(conn, tid, ran_on)
    _at_its_path_again(conn, tid, path)
    rec.switch(home, workspaces="on")
    for _ in range(2):
        assert not kws.carry_shared(conn, asker, path) and kws._at(conn, POOL, path) is None
        kws.backfill(conn, apply=True)
    assert tid in kws.backfill(conn, apply=True)["kept"]
    rec.switch(home, workspaces="off")
    _run(conn, tid, POOL)   # back at its path: there are files again
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kws._at(conn, POOL, path) and kws.carry_shared(conn, asker, path)


def test_a_run_that_goes_on_after_the_reset_of_its_fresh_directory_counts(home, conn, tmp_path):
    """The dispatcher resets a path that the host cannot create after the claim: the run then works at the new one."""
    rec.switch(home, workspaces="off")
    parent, path, _ = _carried_card(conn, tmp_path)
    child = kb.create_task(conn, title="child", assignee="worker", continues=parent)
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="on")
    kws.removed(conn, child, POOL, path)
    rec.switch(home, workspaces="off")
    assert kb.claim_task(conn, parent)
    task = kb.get_task(conn, parent)
    assert kb.reset_foreign_scratch_workspace(conn, task, tmp_path, host=POOL)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (path, parent))
    assert kcont.record_placement(conn, parent, task.current_run_id, POOL)
    rec.switch(home, workspaces="on")
    assert kws.carry_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kws._at(conn, POOL, path) and kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("gives_again", [False, True])
def test_a_giver_s_run_before_it_gave_the_path_away_counts_when_it_is_back(home, conn, tmp_path, gives_again):
    rec.switch(home, workspaces="off")
    parent, path, _ = _carried_card(conn, tmp_path)
    asker, _ = _card(conn, tmp_path, "gamma")
    with kb.write_txn(conn):
        kb._append_event(conn, parent, kws.REMOVED_EVENT, {"host": POOL, "path": path})
    rec.switch(home, workspaces="on")
    assert not kws.carry_shared(conn, asker, path)
    rec.switch(home, workspaces="off")
    _run(conn, parent, POOL)   # the only run after the removal
    kb.create_task(conn, title="child", assignee="worker", continues=parent)
    _at_its_path_again(conn, parent, path)
    if gives_again:
        kb.create_task(conn, title="second", assignee="worker", continues=parent)
    rec.switch(home, workspaces="on")
    assert kws._select(conn, "", ()) == []
    assert [c.host for c in kws._own_no_row(conn, parent)] == [POOL] and kws.carry_shared(conn, asker, path)


@pytest.mark.parametrize("runs", ["the owner", "its successor"])
def test_files_made_after_the_removal_by_the_card_that_removed_them_are_not_hidden(home, conn, tmp_path, runs):
    rec.switch(home, workspaces="off")
    tid, path, _ = _carried_card(conn, tmp_path)
    assert kcont.drop_origin(conn, tid, actor="op", files=[])
    asker, _ = _card(conn, tmp_path, "gamma")
    rec.switch(home, workspaces="on")
    kws.removed(conn, tid, POOL, path)
    other = _works_at(conn, tmp_path, path, POOL)   # no carry led it there
    kws.removed(conn, other, POOL, path)
    assert _rows(conn, other) == [(POOL, path, "gone")] and not kws.carry_shared(conn, asker, path)
    rec.switch(home, workspaces="off")
    if runs == "its successor":
        other = kb.create_task(conn, title="child", assignee="worker", continues=other)
    _run(conn, other, POOL)
    assert kcont.drop_origin(conn, other, actor="op", files=[])
    rec.switch(home, workspaces="on")
    assert kwh.carry_path_shared(conn, asker, path)
    kws.backfill(conn, apply=True)
    assert kwh.carry_path_shared(conn, asker, path)


STEPS = ("carry", "transfer", "removal", "run")


@pytest.mark.parametrize("order", itertools.permutations(STEPS), ids="-".join)
def test_the_rows_say_what_is_on_disk_in_every_order(home, conn, tmp_path, monkeypatch, order):
    """Each order with the switch off for one step. ``near``: all of it on one host. ``far``: the directory removed is
    the first of two carries, and the second goes to a host where another card works at the same path. The files on
    disk are never denied. A path is held without files only where nothing recorded the removal (it was in ``off``) or
    where the backfill lists its carry as undecided, and only there an event must answer. No row is written of a card
    that did not give its directory away."""
    wrong, giver, seed = [], {}, kws._seed

    def checked(what, task_id, call):
        before = _all_rows(conn, task_id, giver.get(task_id))
        out = call()
        if _all_rows(conn, task_id, giver.get(task_id)) != before:
            wrong.append((what, "wrote another card's row"))
        return out
    monkeypatch.setattr(kws, "_seed", lambda c, seen, *a: checked(at, seen.task_id, lambda: seed(c, seen, *a)))
    for at in itertools.product(("near", "far"), STEPS):
        layout, off = at
        rec.switch(home, workspaces="on")
        holder, path = _card(conn, tmp_path, "-".join(at))
        _run(conn, holder, None)
        to, disk = POOL, set()   # the carried directories that are there
        if layout == "far":
            _works_at(conn, tmp_path, path, OTHER)
            _carry(conn, holder, path)
            to, disk = OTHER, {POOL}
        carried = set(disk)
        for step in order:
            rec.switch(home, workspaces="off" if step == off else "on")
            if step == "carry":
                _carry(conn, holder, path, to)
                carried.add(to)
                disk.add(to)
            elif step == "transfer":
                child = kb.create_task(conn, title="child", assignee="worker", continues=holder)
                giver[child], holder = holder, child
            elif step == "removal":
                before = [w for w in _all_rows(conn, holder) if w.host != POOL]
                checked(at, holder, lambda: kws.removed(conn, holder, POOL, path))
                if [w for w in _all_rows(conn, holder) if w.host != POOL] != before:
                    wrong.append((at, "a removal wrote another card's row on another host"))
                disk.discard(POOL)
            else:
                _run(conn, holder, to)
                disk.add(to)
        rec.switch(home, workspaces="on")
        there, asker = bool(disk & carried), _card(conn, tmp_path, "gamma")[0]
        first = kws.carry_shared(conn, asker, path)
        undecided = any(f"path={path} " in line for line in kws.backfill(conn, apply=True)["undecided"])
        for answer in (first, kws.carry_shared(conn, asker, path)):
            if answer != there and (there or not (off == "removal" or undecided)):
                wrong.append((at, f"on disk {there}, answer {answer}"))
        if kws.carried_by_another(conn, asker, path) != answer and not undecided:
            wrong.append((at, "only an event answers after the backfill"))
    assert not wrong


@pytest.mark.parametrize("backfilled", [False, True])
def test_the_dispatcher_does_not_carry_over_a_closed_card_s_directory(board, loop, caplog, backfilled):
    with kb.connect_closing() as conn:
        asker, path = rig._card(conn)
        tid = kb.create_task(conn, title="closed", assignee="alpha")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET workspace_path = ?, status = 'done' WHERE id = ?", (str(path), tid))
            kb._append_event(conn, tid, kwh.CARRIED_EVENT, {"host": "ace-ai", "workspace": str(path), "path": str(path)})
        with open(board / "config.yaml", "a", encoding="utf-8") as f:
            f.write("records:\n  workspaces: 'on'\n")
        if backfilled:
            assert len(kws.backfill(conn, apply=True)["written"]) == 1
            _forget(conn, kwh.CARRIED_EVENT)
        with kb.write_txn(conn):   # the closed card's own path no longer names it
            conn.execute("UPDATE tasks SET workspace_path = NULL WHERE id = ?", (tid,))
        rig._tick_full(conn, defer_pool_clone=True)
        assert not [c for c in loop.calls if c[0] == "rsync"]
        assert bool(_fallbacks(caplog)) is not backfilled
