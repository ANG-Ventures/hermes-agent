"""A reaped kanban worker stuck on the state.db write lock still leaves its blackbox turn row.

2026-12-16 (t_30487928, t_904d7349): daedalus-opus workers finished their cards, then sat on the
state.db write lock until ``reap_terminal_workers`` sent SIGTERM and, 5 s later, SIGKILL. Their
signal handler flushed state.db before writing the blackbox ``turns`` row and kanban workers were
excluded from the provisional abandoned-turn record, so every such worker left ``turn_api_calls``
with no ``turns`` row (blackbox-orphan-guard: 64, 51, 13 orphans on 12-14..12-16), and the SIGKILL
branch of the reap wrote no ``terminal_worker_reaped`` event.

The worker here is a real child process running the real single-query signal handler; its
state.db flush waits inside SQLite's C busy handler on a write lock this test holds, so neither
the handler nor its SIGALRM deadman regains control before the reaper's SIGKILL.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

REPO = Path(__file__).resolve().parents[2]
TID = "20261216_045501_d4ed4a:t_reaped00:5157a11c"

posix_only = pytest.mark.platforms("posix")

_WORKER = textwrap.dedent(
    """
    import sqlite3, sys, threading, time
    from types import SimpleNamespace
    from agent.usage_pricing import CanonicalUsage
    from plugins import blackbox
    from plugins.blackbox import store
    from hermes_cli import lifecycle
    import cli  # noqa: F401  (the handler imports its helpers from cli)
    from agent.execution import enter_process_from_env
    from hermes_cli.cli_single_query import _install_single_query_signal_handlers

    enter_process_from_env()  # as hermes_cli.main does
    tid, state_db, ready = sys.argv[1:4]
    sid = tid.split(":")[0]
    blackbox._config = lambda: {"enabled": True, "alerts_enabled": False,
                                "record_subagents": True, "retention_days": 3650}
    store._connect().close()

    def invoke_hook(name, **kwargs):
        if name == "on_session_end":
            blackbox._on_session_end(**kwargs)
        elif name == "on_turn_abandoned":
            blackbox._on_turn_abandoned(**kwargs)
        return []

    lifecycle.invoke_hook = invoke_hook
    blackbox._on_session_start(session_id=sid)
    blackbox.record_api_call(
        turn_id=tid, seq=0, ts=100.0, provider="claude-alr", model="claude-opus-5-5",
        usage=CanonicalUsage(input_tokens=10, output_tokens=5), api_mode="anthropic_messages",
        sub_key=None, attribution="wire", http_status=200, relay_synthetic=False, route_id=None,
    )

    class LockedStateDB:
        def flush_token_counts(self):
            pass

        def end_session(self, session_id, reason):
            # The session-store flush waits on state.db's write lock, inside SQLite's C busy loop.
            conn = sqlite3.connect(state_db, timeout=120, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")

    agent = SimpleNamespace(
        session_id=sid, _current_turn_id=tid, _current_task_id=tid.split(":")[1],
        _current_api_request_id="", model="claude-opus-5-5", platform="cli", provider="claude-alr",
        context_compressor=None, _blackbox_turn_calls=(tid, []), _session_messages=None,
        _chat_id=None, _active_children=[], _active_children_lock=threading.Lock(),
        _session_db=LockedStateDB(), interrupt=lambda *a, **k: None,
    )
    _install_single_query_signal_handlers(SimpleNamespace(agent=agent, session_id=sid))
    open(ready, "w").close()
    while True:
        time.sleep(0.1)
    """
)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _completed_card_with_worker(conn, pid: int) -> tuple[str, int]:
    tid = kb.create_task(conn, title="finished", assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run_id = kb._current_run_id(conn, tid)
    kbd._set_worker_pid(conn, tid, pid)
    assert kb.complete_task(
        conn, tid, result="done", expected_run_id=run_id, metadata={"verified": "reaper fixture"},
    ) is True
    conn.execute("UPDATE task_runs SET ended_at = ended_at - 600 WHERE id=?", (run_id,))
    return tid, run_id


def _reap_events(conn, tid):
    import json

    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='terminal_worker_reaped'", (tid,),
    )]


@posix_only
def test_worker_reaped_with_sigkill_behind_state_db_lock_leaves_one_interrupted_turn(conn, tmp_path):
    from plugins.blackbox import orphans

    home = Path(os.environ["HERMES_HOME"])
    state_db = tmp_path / "state.db"
    ready = tmp_path / "worker.ready"
    holder = sqlite3.connect(state_db, isolation_level=None)
    holder.execute("CREATE TABLE sessions (id TEXT)")
    holder.execute("BEGIN IMMEDIATE")  # another writer holds state.db for the whole reap
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_KANBAN_TASK": "t_reaped00"}
    for key in ("PYTEST_CURRENT_TEST", "HERMES_KANBAN_EXIT_FILE"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [sys.executable, "-c", _WORKER, TID, str(state_db), str(ready)],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert proc.poll() is None, proc.stderr.read().decode()[-2000:]
            assert time.monotonic() < deadline, "worker never installed its handlers"
            time.sleep(0.1)
        tid, run_id = _completed_card_with_worker(conn, proc.pid)

        sent = []

        def signal_fn(pid, sig):
            sent.append((sig, time.monotonic()))
            os.kill(pid, sig)

        reaped = kbd.reap_terminal_workers(conn, signal_fn=signal_fn)
        proc.wait(timeout=30)
        assert [s for s, _ in sent] == [signal.SIGTERM, signal.SIGKILL]
        assert sent[1][1] - sent[0][1] >= 4.5  # TERM, then KILL after the 5 s poll
        assert proc.returncode == -signal.SIGKILL, proc.stderr.read().decode()[-2000:]

        # A second tick finds the pid gone: the evidence is cleared, no second event. The worker
        # is reported reaped exactly once, on whichever tick saw it dead.
        reaped += kbd.reap_terminal_workers(conn, signal_fn=signal_fn)
        assert reaped == [tid]
        events = _reap_events(conn, tid)
        assert len(events) == 1 and events[0]["sigkill"] is True, events
        run = conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        holder.rollback()
        holder.close()

    with sqlite3.connect(home / "blackbox" / "turns.db") as bb:
        assert bb.execute("SELECT interrupted FROM turns WHERE turn_id = ?", (TID,)).fetchall() == [(1,)]
        assert orphans.orphan_turns(bb, since=0, settle_before=1e12) == []


@posix_only
def test_sigterm_worker_waits_for_a_provisional_record_blocked_on_turns_db(conn, tmp_path):
    """SIGTERM alone, fast state.db, turns.db write-locked until TERM+5.8 s. The provisional record
    holds the session-end lock while it waits on turns.db, so the real emit stands down after 2 s
    (the handler at 6bd08eb4 then exited at TERM+5.5 s with no row); the worker must wait for the
    record, up to its SIGALRM deadman at TERM+6.5 s (Prism 5b1038170548)."""
    from plugins.blackbox import orphans

    home = Path(os.environ["HERMES_HOME"])
    state_db = tmp_path / "state.db"
    ready = tmp_path / "worker.ready"
    env = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_KANBAN_TASK": "t_reaped00"}
    for key in ("PYTEST_CURRENT_TEST", "HERMES_KANBAN_EXIT_FILE"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [sys.executable, "-c", _WORKER, TID, str(state_db), str(ready)],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    holder = None
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert proc.poll() is None, proc.stderr.read().decode()[-2000:]
            assert time.monotonic() < deadline, "worker never installed its handlers"
            time.sleep(0.1)
        holder = sqlite3.connect(home / "blackbox" / "turns.db", isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        os.kill(proc.pid, signal.SIGTERM)
        time.sleep(5.8)
        assert proc.poll() is None, "worker exited while its turn record was still pending"
        holder.rollback()
        proc.wait(timeout=30)
    finally:
        if holder is not None:
            holder.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    with sqlite3.connect(home / "blackbox" / "turns.db") as bb:
        assert bb.execute("SELECT interrupted FROM turns WHERE turn_id = ?", (TID,)).fetchall() == [(1,)]
        assert orphans.orphan_turns(bb, since=0, settle_before=1e12) == []


def _term_ignoring_child(tmp_path):
    ready = tmp_path / "child.ready"
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
         "open(sys.argv[1], 'w').close(); time.sleep(120)", str(ready)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 30
    while not ready.exists():  # handshake: SIGTERM is ignored before the reaper sends it
        assert proc.poll() is None and time.monotonic() < deadline, "child never ignored SIGTERM"
        time.sleep(0.05)
    return proc


@posix_only
def test_sigkill_reap_whose_death_is_not_yet_visible_still_records_the_event(conn, tmp_path):
    """SIGKILL is asynchronous: the pid can still look alive right after it. That branch
    returned with no event and the next tick cleared the row silently. A worker still
    visible at the next tick (uninterruptible I/O) is signalled again, but not re-recorded. The
    card is reported reaped only once its death is seen (Prism 9f917a733660)."""
    proc = _term_ignoring_child(tmp_path)
    sent = []

    def signal_fn(pid, sig):
        sent.append(sig)
        if sig != signal.SIGKILL:  # SIGKILL is held back: the worker stays visible across ticks
            os.kill(pid, sig)

    try:
        tid, run_id = _completed_card_with_worker(conn, proc.pid)

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == []  # still alive: not reaped yet
        assert sent == [signal.SIGTERM, signal.SIGKILL]
        events = _reap_events(conn, tid)
        assert len(events) == 1 and events[0]["sigkill"] is True and events[0]["terminated"] is False, events

        # Next tick, worker still there: signalled again, no second event.
        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == []
        assert sent.count(signal.SIGKILL) == 2
        assert len(_reap_events(conn, tid)) == 1

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]  # death seen: reported once
        assert len(_reap_events(conn, tid)) == 1
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()["worker_pid"] is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
