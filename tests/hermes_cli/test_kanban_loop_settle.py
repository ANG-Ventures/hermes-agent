"""Which ended runs the dispatcher asks their pool host about each tick, and how many at one time (t_49ce70da).

``settle_stops`` asked about the board's newest 5,000 runs, about one day of them, while the card's wait holds for any
run: a run its host could not prove dead for longer was no longer asked and its card waited for ever. And after an
hour that lost many stubs the first tick opened one ssh connection per run.
"""

from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli.test_kanban_loop_host import COMMIT, card  # noqa: F401
from tests.hermes_cli.test_kanban_loop_reattach import (  # noqa: F401
    FENCE, _answered, _answering, _ended_run, _ended_words, _unreached, clock)
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401

pytestmark = pytest.mark.platforms("linux", "macos")

_DEAD = '{"dead": true, "proof": "scan"}'


@pytest.fixture
def klh(clock, monkeypatch):  # health: allow F811 -- pytest fixtures
    from hermes_cli import kanban_loop_host
    monkeypatch.setattr(kanban_loop_host, "_settled_below", {})
    return kanban_loop_host


def _more_cards(count):
    """``count`` further cards, each with a run as :func:`_ended_run` leaves it; ``[(card, run id)]``, oldest first."""
    made = []
    for _ in range(count):
        with kb.connect_closing() as conn:
            tid = kb.create_task(conn, title="c", assignee="alpha", body="do it\nloop: host\n")
            kb.claim_task(conn, tid)
        made.append((tid, _ended_run(tid)))
    return made


def _sent(conn, tid, run_id):
    with kb.write_txn(conn):
        kb._append_event(conn, tid, stub_mod.SENT, {"host": "pool-1", "commit": COMMIT, "fence": FENCE}, run_id=run_id)


def _end(conn, run_id, at):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET ended_at = ?, worker_pid = NULL WHERE id = ?", (at, run_id))


def test_a_run_older_than_a_day_of_runs_is_still_asked_about(card, klh):  # health: allow F811 -- pytest fixtures
    run_id = _ended_run(card)
    ask, asked = _answering(_DEAD)
    with kb.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET ended_at = ? WHERE id = ?", (int(time.time()) - 3 * 86400, run_id))
            conn.executemany("INSERT INTO task_runs (task_id, status, started_at, ended_at) VALUES ('t_other', 'done', 1, 2)",
                             [()] * 5001)
        klh.settle_stops(conn, ask)
        assert asked == [("pool-1", FENCE, card)]
        _answered(klh)
        klh.settle_stops(conn, ask)
        assert [w["how"] for w in _ended_words(conn, run_id)] == ["dead"] and klh.stop_wait(conn, card, int(time.time())) is None


def test_a_run_that_was_running_while_newer_ones_were_settled_is_asked_about_once_it_ends(card, klh):  # health: allow F811 -- pytest fixtures
    """Only the run id below which nothing is left is remembered. It never passes a run that still runs."""
    ask, asked = _answering(_DEAD)
    (newer, newer_run), = _more_cards(1)
    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, card).current_run_id         # running, its start not sent yet
        assert run_id < newer_run
        for _ in range(2):
            klh.settle_stops(conn, ask)
            _answered(klh)
        assert asked == [("pool-1", FENCE, newer)] and len(_ended_words(conn, newer_run)) == 1
        _sent(conn, card, run_id)
        _end(conn, run_id, int(time.time()))
        klh.settle_stops(conn, ask)
        assert asked[1:] == [("pool-1", FENCE, card)]


def test_a_start_sent_right_after_its_run_was_ended_is_asked_about(card, klh):  # health: allow F811 -- pytest fixtures
    """A reclaim ends the run row seconds before its stub, which may have written that its start goes out."""
    ask, asked = _answering(_DEAD)
    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, card).current_run_id
        _end(conn, run_id, int(time.time()))
        klh.settle_stops(conn, ask)
        assert asked == []
        _sent(conn, card, run_id)
        klh.settle_stops(conn, ask)
        assert asked == [("pool-1", FENCE, card)]


def test_settled_runs_are_not_looked_at_again(card, klh):  # health: allow F811 -- pytest fixtures
    ask, _asked = _answering(_DEAD)
    run_id = _ended_run(card)
    with kb.connect_closing() as conn:
        _end(conn, run_id, int(time.time()) - 7200)
        for _ in range(2):
            klh.settle_stops(conn, ask)
            _answered(klh)
        klh.settle_stops(conn, ask)
        board = conn.execute("PRAGMA database_list").fetchone()[2]
        assert klh._settled_below[board] == run_id + 1


def test_a_tick_opens_no_more_connections_than_the_cap(card, klh):  # health: allow F811 -- pytest fixtures
    """Twelve runs lost their stubs at once. Eight hosts are asked, the other four when those have answered."""
    runs = [(card, _ended_run(card)), *_more_cards(11)]
    ask, asked = _answering(_DEAD)
    with kb.connect_closing() as conn:
        klh.settle_stops(conn, ask)
        assert [a[2] for a in asked] == [tid for tid, _run in runs[:klh.STOP_ASKS]]
        open_now = [a.proc for a in klh._asking.values() if a.proc is not None]
        assert len(open_now) == klh.STOP_ASKS == 8
        _answered(klh)
        klh.settle_stops(conn, ask)                             # reads eight proofs, asks the four that waited
        assert [a[2] for a in asked[8:]] == [tid for tid, _run in runs[8:]]
        _answered(klh)
        klh.settle_stops(conn, ask)
        assert all([w["how"] for w in _ended_words(conn, run)] == ["dead"] for _tid, run in runs) and not klh._asking


def test_under_the_cap_the_runs_asked_longest_ago_go_first(card, klh):  # health: allow F811 -- pytest fixtures
    """Hosts that answer nothing are asked again every tick: they do not keep the runs behind them from being asked."""
    runs = [(card, _ended_run(card)), *_more_cards(9)]
    silent, asked = _unreached()
    with kb.connect_closing() as conn:
        klh.settle_stops(conn, silent)
        _answered(klh)
        klh.settle_stops(conn, silent)
        assert [a[2] for a in asked[8:]] == [tid for tid, _run in runs[8:] + runs[:6]]
        assert all(_ended_words(conn, run) == [] for _tid, run in runs)
