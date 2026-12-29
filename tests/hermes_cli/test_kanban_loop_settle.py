"""Which ended runs the dispatcher asks their pool host about each tick, and how many at one time (t_49ce70da).

``settle_stops`` asked about the board's newest 5,000 runs, about one day of them, while the card's wait holds for any
run: a run its host could not prove dead for longer was no longer asked and its card waited for ever. And after an
hour that lost many stubs the first tick opened one ssh connection per run.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

import pytest

from hermes_cli import kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, attach_argv, card  # noqa: F401
from tests.hermes_cli.test_kanban_loop_reattach import (  # noqa: F401
    FENCE, _answered, _answering, _ended_run, _ended_words, _fake_ssh, _unreached, clock)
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


def _told(conn, klh, ask):
    """One tick that asks, and the next that reads the answer."""
    klh.settle_stops(conn, ask)
    _answered(klh)


def _waiting(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?", (tid,))


@pytest.fixture
def unproven(card, klh, clock):  # health: allow F811 -- pytest fixtures
    """The card waits for its next run; its host answered for over an hour that something of the last one lives."""
    run_id = _ended_run(card, stub_mod.Stub(COMMIT).fence)
    cannot, _asked = _answering('{"dead": false, "proof": null}')
    with kb.connect_closing() as conn:
        _waiting(conn, card)
        _told(conn, klh, cannot)
        clock["mono"] = klh.ASK_SECONDS - 60
        for _ in range(2):
            _told(conn, klh, cannot)
        assert kb.get_task(conn, card).status == "ready"        # not before its hour
        clock["mono"] = klh.ASK_SECONDS + 60
        for _ in range(3):
            _told(conn, klh, cannot)
        yield conn, run_id, cannot


def _let_start_beside(tid, run_id):
    """The operator's answer, as the question tells him to type it; the exit code."""
    parser = kanban.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    with pytest.MonkeyPatch.context() as terminal:
        terminal.delenv("HERMES_KANBAN_TASK", raising=False)    # his, not a worker's
        return kanban.kanban_command(parser.parse_args(["unblock", "--start-beside", str(run_id), tid]))


def test_a_run_its_host_cannot_prove_dead_is_put_to_the_operator_once(card, klh, clock, unproven):  # health: allow F811 -- pytest fixtures
    """The card waited for ever, and nobody was told. It is blocked with the question now, which the pager for such
    blocks sends; the host is asked on; nothing is asked twice."""
    conn, run_id, cannot = unproven
    clock["mono"] = 50 * klh.ASK_SECONDS
    _told(conn, klh, cannot)
    task = kb.get_task(conn, card)
    blocks = [e.payload for e in kb.list_events(conn, card) if e.kind == "blocked"]
    assert (task.status, task.block_kind, len(blocks)) == ("blocked", "needs_input", 1)
    from hermes_cli import kanban_human_ask
    assert all(label in blocks[0]["reason"] for label in kanban_human_ask._LABELS)
    assert f"`hermes kanban unblock --start-beside {run_id} {card}`" in blocks[0]["reason"]
    assert "pool-1" in blocks[0]["reason"] and stub_mod.Stub(COMMIT).fence in blocks[0]["reason"]
    assert _ended_words(conn, run_id) == [] and klh.stop_wait(conn, card, int(time.time())) == klh.STOP_WAIT


def test_the_operators_answer_starts_the_next_run_without_the_proof(card, klh, unproven):  # health: allow F811 -- pytest fixtures
    conn, run_id, cannot = unproven
    assert _let_start_beside(card, run_id) == 0
    _told(conn, klh, cannot)
    assert [w["how"] for w in _ended_words(conn, run_id)] == ["operator"]
    assert klh.stop_wait(conn, card, int(time.time())) is None and kb.get_task(conn, card).status == "ready"


def test_an_answer_about_another_run_or_to_another_block_is_refused(card, klh, unproven):  # health: allow F811 -- pytest fixtures
    conn, run_id, cannot = unproven
    assert _let_start_beside(card, run_id + 1) == 1 and kb.get_task(conn, card).status == "blocked"
    assert kb.unblock_task(conn, card) and kb.block_task(conn, card, reason="not now", kind="needs_input", loop_breaker=False)
    assert _let_start_beside(card, run_id) == 1 and kb.get_task(conn, card).status == "blocked"
    _told(conn, klh, cannot)
    assert _ended_words(conn, run_id) == [] and klh.stop_wait(conn, card, int(time.time())) == klh.STOP_WAIT


def _scheduled_and_woken(conn, tid):
    from hermes_cli.kanban_db_schedule import wake_due_scheduled
    wake = int(time.time()) + 60
    assert kb.schedule_task(conn, tid, reason="later", wake_at=wake) and kb.set_schedule_wake(conn, tid, wake_at=wake, actor="op")[0]
    assert wake_due_scheduled(conn, now=wake + 1) == [tid]


def _retried_by_the_gateway(conn, tid):
    from gateway import kanban_boomerang_wake as wake
    task = kb.get_task(conn, tid)
    block, = [e.id for e in kb.list_events(conn, tid) if e.kind == "blocked"]
    entry = {"row": "blocked_assess", "task_id": tid, "event_id": block, "delegation_id": "del-1", "assessed_last_comment": 0,
             "assessed_card_digest": kb.card_text_digest(task.title, task.body)}
    wake._write_action(kb, conn, entry, {"action": "retry", "summary": "again"})


@pytest.mark.parametrize("unblocked_by", [_scheduled_and_woken, _retried_by_the_gateway])
def test_an_unblock_no_operator_made_is_not_his_answer_and_the_question_is_asked_again(card, klh, unproven, unblocked_by):  # health: allow F811 -- pytest fixtures
    """Each writes the ``unblocked`` event a person's unblock writes. Taken for his answer, it started the next run
    beside one that nobody had accepted."""
    conn, run_id, cannot = unproven
    unblocked_by(conn, card)
    assert kb.get_task(conn, card).status == "ready"
    for _ in range(3):
        _told(conn, klh, cannot)
    assert _ended_words(conn, run_id) == [] and klh.stop_wait(conn, card, int(time.time())) == klh.STOP_WAIT
    asked = [e for e in kb.list_events(conn, card) if e.kind == "blocked"]
    assert len(asked) == 2 and kb.get_task(conn, card).status == "blocked"
    assert _let_start_beside(card, run_id) == 0                 # his answer, to the block that stands
    _told(conn, klh, cannot)
    assert [w["how"] for w in _ended_words(conn, run_id)] == ["operator"]


_ONE_LOOP = """
import os, sys, types
sys.path.insert(0, @REPO@)
os.environ["HOME"] = @HOME@
import hermes_cli
from hermes_cli import kanban_loop_remote as r
r.check_ready = lambda start: None
hermes_cli.main = types.SimpleNamespace(main=lambda: open(@RAN@, "a").write("ran\\n"))
r.main()
"""


@pytest.mark.parametrize("answered", [True, False])
def test_the_same_host_starts_the_run_the_operator_allowed_and_no_other(card, klh, unproven, tmp_path, monkeypatch, answered):  # health: allow F811 -- pytest fixtures
    """The real stub and the real attach. The host still cannot prove the older run dead and refuses a start beside it:
    also the one the operator had just allowed, on every try."""
    conn, run_id, cannot = unproven
    old, host_home, ran = stub_mod.Stub(COMMIT).fence, tmp_path / "host-home", tmp_path / "ran"
    (host_home / ".hermes-worker" / "loops" / old).mkdir(parents=True)
    assert _let_start_beside(card, run_id) == 0 if answered else kb.unblock_task(conn, card)
    if answered:
        _told(conn, klh, cannot)
        assert [w["how"] for w in _ended_words(conn, run_id)] == ["operator"]
    task = kb.claim_task(conn, card)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
    script, text = tmp_path / "loop.py", _ONE_LOOP
    for name, value in {"REPO": REPO, "HOME": host_home, "RAN": ran}.items():
        text = text.replace(f"@{name}@", repr(str(value)))
    script.write_text(text, encoding="utf-8")
    lives = f"real = a.end_run; a.end_run = lambda root, fence, grace=0: None if fence == {old!r} else real(root, fence, grace)"
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: attach_argv(script, host_home, lives))
    monkeypatch.setattr(sys, "argv", ["stub"])
    monkeypatch.setenv(stub_mod.WAITS_ENV, "1")
    code = stub_mod.main()
    assert (code == 0, ran.exists()) == (answered, answered)


def test_a_proof_that_comes_after_the_question_answers_it(card, klh, unproven):  # health: allow F811 -- pytest fixtures
    conn, run_id, _cannot = unproven
    ask, _asked = _answering(_DEAD)
    for _ in range(2):
        _told(conn, klh, ask)
    assert [w["how"] for w in _ended_words(conn, run_id)] == ["dead"]
    assert kb.get_task(conn, card).status == "ready"


def test_a_proof_does_not_lift_a_block_somebody_else_made_since(card, klh, unproven):  # health: allow F811 -- pytest fixtures
    conn, run_id, _cannot = unproven
    ask, _asked = _answering(_DEAD)
    assert kb.unblock_task(conn, card) and kb.block_task(conn, card, reason="not now", kind="needs_input", loop_breaker=False)
    for _ in range(2):
        _told(conn, klh, ask)
    assert _ended_words(conn, run_id) and kb.get_task(conn, card).status == "blocked"


def test_many_stubs_reclaimed_in_one_tick_share_the_wait_for_their_hosts(card, klh, monkeypatch):  # health: allow F811 -- pytest fixtures
    """Each gets the five seconds of any worker. The twelve more for the host's proof were each stub's own: twenty of
    them held the dispatcher for 340 seconds."""
    monkeypatch.setattr(klh, "_waited_over", [])
    runs = [_ended_run(card), *(run for _tid, run in _more_cards(3))]
    with kb.connect_closing() as conn:
        alone = klh.term_polls(conn, runs[0])
        assert alone > 10 and klh.term_polls(conn, None) == 10
        assert [len(list(klh.term_waits(conn, run))) for run in runs] == [alone, 10, 10, 10]
        klh.requeue_refused(conn)                               # the next tick
        assert klh.term_polls(conn, runs[0]) == alone


def test_a_clock_set_back_an_hour_does_not_keep_a_dead_worker_running(card, monkeypatch):  # health: allow F811 -- pytest fixtures
    """The start of the run is wall time. With the clock an hour behind it the worker read as just launched until the
    clock had caught up. The launch is also counted on the clock nothing can set."""
    from types import SimpleNamespace
    from hermes_cli import kanban_db_dispatch as kbd, kanban_launch_grace
    ahead = {"mono": 0.0}
    gone = subprocess.Popen(["true"])
    gone.wait()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        for table, at in (("tasks", "id"), ("task_runs", "task_id")):
            conn.execute(f"UPDATE {table} SET worker_pid = ?, started_at = ? WHERE {at} = ?", (gone.pid, int(time.time()) + 3600, card))
    monkeypatch.setattr(kanban_launch_grace, "_launches", {})
    monkeypatch.setattr(kanban_launch_grace, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: time.monotonic() + ahead["mono"]}))
    grace, started = kb._resolve_crash_grace_seconds(), time.time() + 3600
    with kb.connect_closing() as conn:
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, card).status == "running"      # it may just have been launched
        ahead["mono"] = grace + 1
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, card).status != "running"
    ahead["mono"] = 0.0
    launching = lambda at: kanban_launch_grace.launching(card, at, grace)
    assert grace > 1 and launching(started) and launching(started)
    ahead["mono"] = grace + 1
    assert not launching(started)
    assert launching(started + 5)                               # a new start of the card has its own wait
    assert not launching(time.time() - grace - 1) and not launching(None)


def test_the_tick_that_finds_a_stub_dead_asks_its_host_and_starts_the_card_on_the_proof(card, tmp_path, monkeypatch, klh):  # health: allow F811 -- pytest fixtures
    """The stub drill of 2026-12-28 (t_08afc3b5): a stub ended with signal 9, its host reachable. The host was asked
    one tick after the one that booked the crash and its answer read one tick after that, on a board whose ticks were
    five minutes apart: proof after twelve minutes for an answer the host gives in seconds. The tick that finds the
    stub dead asks, and the card's start in that tick takes the answer."""
    from hermes_cli import kanban_db_dispatch as kbd
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    _fake_ssh(tmp_path, monkeypatch, '{"here": true}\n{"dead": true, "proof": "reaper", "log_size": 3}')
    stub = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with kb.connect_closing() as conn:
        run_id = kb.get_task(conn, card).current_run_id
        with kb.write_txn(conn):
            kb._append_event(conn, card, stub_mod.SENT, {"host": "pool-1", "commit": COMMIT, "fence": FENCE}, run_id=run_id)
        assert kbd._set_worker_pid(conn, card, stub.pid, run_id=run_id)
        stub.kill()
        stub.wait()
        assert kbd.detect_crashed_workers(conn) == [card]       # one tick: the crash is booked, and the host asked
        _answered(klh)                                          # the host ends the loop and proves it, in seconds
        assert json.loads((tmp_path / "asked").read_text(encoding="utf-8")) == {"fence": FENCE, "stop": True}
        assert klh.stop_wait(conn, card, int(time.time())) is None      # the same tick, when it comes to the card
        assert _ended_words(conn, run_id) == [{"how": "dead", "proof": "reaper", "by": "dispatcher"}]
        kbd.detect_crashed_workers(conn)
        assert len(_ended_words(conn, run_id)) == 1 and not klh._asking     # settled once, nobody is asked again
