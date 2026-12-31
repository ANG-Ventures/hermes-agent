"""The TTL sweep judges a run by its OWN activity (t_e5629cbe).

``tasks.last_heartbeat_at`` used to survive a requeue. On 2026-12-26 the sweep read an
earlier run's beat as the new run's silence and killed three healthy workers
17-18 minutes into their runs (t_de53e96d, t_9a32847c, t_2ee104f0). The board clears
the beat when a run ends since t_27b3ae0c; the sweep must not rely on it.

Every worker here is a real child process, the board is a throwaway file, and
signals are really delivered unless a test says otherwise.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

SILENT = kb.DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS + 60
OFF_SWITCH = "HERMES_KANBAN_RECLAIM_CARD_HEARTBEAT"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv(OFF_SWITCH, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.discard(str(kb.kanban_db_path(board="default").resolve()))
    kb.init_db()
    with kb.connect() as c:
        yield c


@pytest.fixture
def spawn():
    children: list[subprocess.Popen] = []

    def _spawn() -> subprocess.Popen:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        children.append(child)
        return child

    yield _spawn
    for child in children:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def _start_run(conn, tid, child) -> int:
    """Claim the card and stamp ``child`` as its worker, as the dispatcher does."""
    assert kb.claim_task(conn, tid) is not None
    assert kbd._set_worker_pid(conn, tid, child.pid)
    return _row(conn, tid)["current_run_id"]


def _backdate(conn, tid, *, run_age, beat_age):
    """The current run started ``run_age`` s ago, the card's last beat is
    ``beat_age`` s old, and the claim TTL has just run out."""
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET started_at = ?, claim_expires = ? "
            "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
            (now - run_age, now - 10, tid),
        )
        # Seed the legacy card-only beat after the run trigger mirrors expiry.
        conn.execute(
            "UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?",
            (now - beat_age, tid),
        )


def _card_with_inherited_beat(conn, spawn, *, run_age=1000):
    """Run 1 beats, dies and is requeued; run 2 is live and has not beaten yet. The board clears the old beat;
    ``_backdate`` puts one back on the card, as a board without the claim triggers leaves it."""
    tid = kb.create_task(conn, title="second run", assignee="a")
    first = spawn()
    _start_run(conn, tid, first)
    assert kbd.heartbeat_worker(conn, tid)
    first.kill()
    first.wait(timeout=10)
    assert kb.reclaim_task(conn, tid, reason="first run died")
    assert _row(conn, tid)["last_heartbeat_at"] is None, "the claim copy ends with its run (t_27b3ae0c)"
    child = spawn()
    _start_run(conn, tid, child)
    _backdate(conn, tid, run_age=run_age, beat_age=SILENT)
    return tid, child


def _silent_card(conn, spawn):
    """One run whose own last beat is past the window."""
    tid = kb.create_task(conn, title="silent run", assignee="a")
    child = spawn()
    _start_run(conn, tid, child)
    _backdate(conn, tid, run_age=2 * SILENT, beat_age=SILENT)
    return tid, child


def _row(conn, tid):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


def _events(conn, tid, kind):
    return [
        json.loads(r["payload"] or "{}")
        for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (tid, kind),
        )
    ]


def _assert_kept(conn, tid, child):
    row = _row(conn, tid)
    assert child.poll() is None, "a healthy worker was killed"
    assert (row["status"], row["worker_pid"]) == ("running", child.pid)


def test_new_run_is_not_killed_on_the_previous_runs_heartbeat(conn, spawn):
    tid, child = _card_with_inherited_beat(conn, spawn)

    assert kb.release_stale_claims(conn) == 0

    _assert_kept(conn, tid, child)
    assert _events(conn, tid, "claim_extended")


def test_beats_that_land_during_a_slow_pass_keep_their_workers(conn, spawn):
    cards = dict(_silent_card(conn, spawn) for _ in range(4))
    pids = {child.pid: tid for tid, child in cards.items()}
    signalled: list[str] = []

    def beat_while_killing(pid, sig):
        """The first kill is slow; every other worker beats before it returns."""
        if pid in pids and pids[pid] not in signalled:
            signalled.append(pids[pid])
            if len(signalled) == 1:
                with kb.connect() as other:
                    for tid in cards.keys() - set(signalled):
                        assert kbd.heartbeat_worker(other, tid)
        os.kill(pid, sig)

    assert kb.release_stale_claims(conn, signal_fn=beat_while_killing) == 1

    assert len(signalled) == 1
    for tid in cards.keys() - set(signalled):
        _assert_kept(conn, tid, cards[tid])


def test_run_silent_on_its_own_account_is_reclaimed(conn, spawn):
    tid, child = _silent_card(conn, spawn)

    assert kb.release_stale_claims(conn) == 1

    assert child.wait(timeout=10) != 0
    assert _row(conn, tid)["status"] == "ready"
    event = _events(conn, tid, "reclaimed")[-1]
    assert event["heartbeat_stale"] is True and event["terminated"] is True


def test_run_that_never_beat_is_reclaimed_once_its_own_age_passes_the_window(conn, spawn):
    tid, child = _card_with_inherited_beat(conn, spawn, run_age=SILENT)

    assert kb.release_stale_claims(conn) == 1

    assert child.wait(timeout=10) != 0
    assert _row(conn, tid)["status"] == "ready"


def test_beating_worker_is_kept(conn, spawn):
    tid, child = _silent_card(conn, spawn)
    assert kbd.heartbeat_worker(conn, tid)

    assert kb.release_stale_claims(conn) == 0

    _assert_kept(conn, tid, child)


def test_worker_that_survives_the_signal_keeps_the_card(conn, spawn):
    tid, child = _silent_card(conn, spawn)

    assert kb.release_stale_claims(conn, signal_fn=lambda _pid, _sig: None) == 0

    _assert_kept(conn, tid, child)
    assert kb.claim_task(conn, tid) is None, "a second worker got the card beside a live one"


def test_run_replaced_during_the_pass_is_neither_signalled_nor_released(conn, spawn):
    cards = dict(_silent_card(conn, spawn) for _ in range(2))
    successor: dict = {}
    signalled: list[int] = []

    def replace_other_card(pid, sig):
        signalled.append(pid)
        if not successor:
            tid = next(t for t, c in cards.items() if c.pid != pid)
            successor.update(tid=tid, old=cards[tid], child=spawn())
            cards[tid].kill()
            cards[tid].wait(timeout=10)
            with kb.connect() as other:
                assert kb.reclaim_task(other, tid, reason="replaced")
                successor["run_id"] = _start_run(other, tid, successor["child"])
        os.kill(pid, sig)

    assert kb.release_stale_claims(conn, signal_fn=replace_other_card) == 1

    assert successor["child"].pid not in signalled
    _assert_kept(conn, successor["tid"], successor["child"])
    assert _row(conn, successor["tid"])["current_run_id"] == successor["run_id"]
    assert kb.claim_task(conn, successor["tid"]) is None


def test_off_switch_restores_the_card_level_comparison(conn, spawn, monkeypatch):
    monkeypatch.setenv(OFF_SWITCH, "1")
    tid, child = _card_with_inherited_beat(conn, spawn)

    assert kb.release_stale_claims(conn) == 1

    assert child.wait(timeout=10) != 0
    assert _events(conn, tid, "reclaimed")[-1]["heartbeat_stale"] is True
