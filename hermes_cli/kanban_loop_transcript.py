"""Bring home the transcript of a worker run that ended on its pool host without sending it.

A loop sends its session store over its stub's connection as the last thing it does
(``kanban_loop_remote.send_transcript_home``). One that is killed never comes to that: a reclaim, a timeout, a lost
connection, a crash. Nor is a store home that the stub refused. Whoever writes that such a run is over on its host, the
stub or the dispatcher, then writes :data:`OWED` on it, with the host and the path of the store. Each tick the
dispatcher fetches what is owed (:func:`bring_home`), in processes of their own, and never waits for one:

- :func:`fetch`, on the board's host as the run's profile, connects to the pool host and imports what it gets with the
  stub's own importer, which leaves a session that is here already as it is. So a fetch can be made twice. It writes
  :data:`CAME` on the run itself, which ends it: the dispatcher that started it may be gone by then
  (``hermes kanban dispatch`` makes one tick). It is told the run and reads the rest itself: the dispatcher's process
  outlives deploys, and its code from before one starts the fetch of the code after it;
- :func:`main`, on the pool host, packs the store and the run's turns as the loop would have. It only reads them.

Each start is a :data:`TRIED` on the run, so every dispatcher knows when the next one is due: later each time, until the
run ended :data:`KEPT_SECONDS` ago: a pool host removes a run's home after seven idle days.

Every import beyond the standard library is inside a function, as in ``kanban_loop_stub``.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

OWED = "loop_host_transcript_owed"      # on a run that is over on its host: its store is still there; host and path
TRIED = "loop_host_transcript_tried"    # on that run: a fetch was started; with ``why``, one failed
CAME = "loop_host_transcript"           # on that run: ``home``, or ``no store`` when the host has none (killed before it had one)
KEPT_SECONDS = 6 * 86400
FETCHES = 4                 # at one time, over every board of this process
FETCH_SECONDS = 600         # one that takes longer ends itself; the next may start this long after the first start,
RETRY_MAX_SECONDS = 6 * 3600    # and twice as long after each further one, up to this
SSH_SECONDS = 300
NO_STORE = 44               # exit code of the pool host's end: it has no such store

_running: list[subprocess.Popen] = []


def _start(conn: sqlite3.Connection, board: str, event: Any) -> subprocess.Popen:
    """Start :func:`fetch` for the run of an :data:`OWED` ``event``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    run = kb.get_run(conn, event.run_id)
    profile = normalize_profile_name(run.profile if run and run.profile else "default")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_HOME=resolve_profile_env(profile), HERMES_PROFILE=profile, PYTHONPATH=project_root_str())
    # Its own session and no pipe of this process: a one-tick dispatcher ends before it, and nobody waits for it.
    return subprocess.Popen(
        [sys.executable, "-P", "-m", __name__, board, event.task_id, str(event.run_id)], env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)  # detached-spawn: ok — its own alarm ends it


def _due(conn: sqlite3.Connection, run_id: int) -> bool:
    from hermes_cli.kanban_db_graph import run_events
    starts = [e.created_at for e in run_events(conn, run_id, TRIED) if "why" not in (e.payload or {})]
    return not starts or time.time() - starts[-1] >= min(FETCH_SECONDS * 2 ** (len(starts) - 1), RETRY_MAX_SECONDS)


def bring_home(conn: sqlite3.Connection, start: Callable[..., subprocess.Popen] = _start) -> None:
    """Start fetching the transcripts this board's ended runs owe, while fewer than :data:`FETCHES` run. Those that
    were tried wait their time, so a host that is away keeps none back."""
    from hermes_cli.kanban_db_graph import add_run_event, unsettled_run_events
    board = conn.execute("PRAGMA database_list").fetchone()[2]
    _running[:] = [p for p in _running if p.poll() is None]
    owed = unsettled_run_events(conn, OWED, CAME, time.time() - KEPT_SECONDS)
    # One fetch a run: a stub killed between its two words left one event, and the dispatcher then another.
    for run_id, event in {e.run_id: e for e in owed if e.run_id is not None}.items():
        if len(_running) >= FETCHES:
            return
        if not _due(conn, run_id):
            continue
        add_run_event(board, event.task_id, run_id, TRIED)
        try:
            _running.append(start(conn, board, event))
        except (OSError, ValueError) as exc:        # no process, or a profile that was removed
            add_run_event(board, event.task_id, run_id, TRIED, why=f"{type(exc).__name__}: {exc}"[:300])


def _take(task_id: str, owed: dict) -> str:
    """Read the store that ``owed`` (the payload of :data:`OWED`) names from its pool host, and the turns beside it, and
    import them into this process's profile: the word for :data:`CAME`. Raises unless every session and every turn of it
    is here now."""
    from hermes_cli.kanban_loop_host import commit_on, pool_host_named
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv, import_transcript, import_turns
    host, commit = pool_host_named(owed["host"]), commit_on(owed["host"])
    if host is None or commit is None:
        raise ValueError(f"{owed['host']} is in no pool")
    remote = boot_remote(commit, entry="hermes_cli.kanban_loop_transcript", before=f"export HERMES_KANBAN_TASK={task_id}; ")
    got = subprocess.run(host_ssh_argv(host, remote), input=json.dumps({"store": owed["transcript"]}).encode() + b"\n",
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=SSH_SECONDS)
    if got.returncode == NO_STORE:
        return "no store"
    if got.returncode:
        raise OSError(f"the host ended with exit code {got.returncode}: {got.stderr.decode(errors='replace').strip()[-200:]}")
    sent = json.loads(got.stdout.splitlines()[-1])      # the last line: a login shell may print before it
    added, present, total = import_transcript(gzip.decompress(base64.b64decode(sent["packed"], validate=True)))
    import_turns(sent, owed["host"])
    if added + present != total:
        raise ValueError(f"{added} added, {present} present, of {total} sessions")
    return "home"


def fetch(board: str, task_id: str, run_id: str, *_older: str) -> None:
    """The board's host: :func:`_take`, and how it went written on the run. A dispatcher that still runs the code from
    before 2027-01-02 says more than the run; that is read here too, and not from it."""
    from hermes_cli.kanban_db_graph import add_run_event, board_run_event
    signal.alarm(FETCH_SECONDS)         # windows-footgun: ok — a board host with pool hosts is POSIX
    try:
        kind, word = CAME, {"how": _take(task_id, board_run_event(board, int(run_id), OWED))}
    except Exception as exc:  # health: allow BLE001 -- this process has no log: whatever failed is written on the run
        kind, word = TRIED, {"why": f"{type(exc).__name__}: {exc}"[:300]}
    add_run_event(board, task_id, int(run_id), kind, **word)


def main() -> None:
    """The pool host: the store named on the input, packed, as one line of output."""
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                       # whatever an import prints is not the answer
    store = Path(json.loads(sys.stdin.buffer.readline())["store"])
    if not store.exists():
        sys.exit(NO_STORE)
    with tempfile.TemporaryDirectory(prefix="transcript-home-") as home:
        os.environ["HERMES_HOME"] = home    # an import fills the home it finds: not the run's, which was emptied for space
        from hermes_cli.kanban_loop_remote import pack_store, pack_turns
        out.write(json.dumps({"packed": pack_store(store), **pack_turns(store.parent)}).encode() + b"\n")
    out.close()


if __name__ == "__main__":
    fetch(*sys.argv[1:])
