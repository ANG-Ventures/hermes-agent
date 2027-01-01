"""Bring home the transcript of a worker run that ended on its pool host without sending it.

A loop sends its session store over its stub's connection as the last thing it does
(``kanban_loop_remote.send_transcript_home``). One that is killed never comes to that: a reclaim, a timeout, a lost
connection, a crash. Nor is a store home that the stub refused. Whoever writes that such a run is over on its host, the
stub or the dispatcher, then writes :data:`OWED` on it, with the host and the path of the store. Each tick the
dispatcher fetches what is owed (:func:`bring_home`), in processes of their own, and never waits for one:

- :func:`fetch`, on the board's host as the run's profile, connects to the pool host and imports what it gets with the
  stub's own importer, which leaves a session that is here already as it is. So a fetch can be made twice;
- :func:`main`, on the pool host, packs the store as the loop would have. It only reads the store.

:data:`CAME` on the run ends it. A fetch that failed is made again, later each time, until the run ended
:data:`KEPT_SECONDS` ago: a pool host removes a run's home after seven idle days.

Every import beyond the standard library is inside a function, as in ``kanban_loop_stub``.
"""
from __future__ import annotations

import base64
import dataclasses
import gzip
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import IO, Any, Callable, Optional

logger = logging.getLogger(__name__)
OWED = "loop_host_transcript_owed"      # on a run that is over on its host: its store is still there; host and path
CAME = "loop_host_transcript"           # on that run: ``home``, or ``no store`` when the host has none (killed before it had one)
KEPT_SECONDS = 6 * 86400
FETCHES = 4                 # at one time, over every board of this process
FETCH_SECONDS = 600         # one that takes longer is ended and made again later
RETRY_SECONDS = 300         # after the first failure; twice as long after each further one,
RETRY_MAX_SECONDS = 6 * 3600    # up to this
SSH_SECONDS = 300
NO_STORE = 44               # exit code of both ends: the host has no such store


@dataclasses.dataclass
class _Fetch:
    proc: Optional[subprocess.Popen] = None
    said: Optional[IO[bytes]] = None
    since: float = 0.0
    tries: int = 0
    due: float = float("-inf")


_fetching: dict[tuple[str, int], _Fetch] = {}       # (board file, run id) -> the fetching of its store


def _start(conn: sqlite3.Connection, event: Any, said: IO[bytes]) -> Optional[subprocess.Popen]:
    """Start :func:`fetch` for the run of an :data:`OWED` ``event``; None when its host is in no pool any more."""
    from hermes_cli import kanban_db as kb
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli.kanban_loop_host import commit_on, pool_host_named
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    owed = event.payload
    host, commit = pool_host_named(owed["host"]), commit_on(owed["host"])
    if host is None or commit is None:
        return None
    run = kb.get_run(conn, event.run_id)
    profile = normalize_profile_name(run.profile if run and run.profile else "default")
    remote = boot_remote(commit, entry=__name__, before=f"export HERMES_KANBAN_TASK={event.task_id}; ")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_HOME=resolve_profile_env(profile), HERMES_PROFILE=profile, PYTHONPATH=project_root_str())
    return subprocess.Popen(
        [sys.executable, "-P", "-m", __name__, owed["transcript"], *host_ssh_argv(host, remote)],
        stdin=subprocess.DEVNULL, stdout=said, stderr=said, env=env)


def _ended(state: _Fetch, run_id: int) -> Optional[str]:
    """Book a fetch that has ended or takes too long: the word for :data:`CAME`, or None when it is to be made again."""
    proc, said = state.proc, state.said
    assert proc is not None and said is not None, "only a started fetch ends"
    if proc.poll() is None:
        proc.kill()
        proc.wait()
    said.seek(0)
    last = (said.read().decode(errors="replace").strip().splitlines() or ["it said nothing"])[-1]
    said.close()
    state.proc = state.said = None
    if proc.returncode in (0, NO_STORE):
        return "home" if proc.returncode == 0 else "no store"
    _again(state, run_id, f"rc {proc.returncode}: {last[:300]}")
    return None


def _again(state: _Fetch, run_id: int, why: str) -> None:
    wait = min(RETRY_SECONDS * 2 ** state.tries, RETRY_MAX_SECONDS)
    state.tries, state.due = state.tries + 1, time.monotonic() + wait
    logger.warning("kanban: transcript of run %s not fetched (%s); again in %d min", run_id, why, wait // 60)


def bring_home(conn: sqlite3.Connection, start: Callable[..., Optional[subprocess.Popen]] = _start) -> None:
    """Fetch the transcripts this board's ended runs owe: read the fetches that have ended, and start others while
    fewer than :data:`FETCHES` run. Those that failed wait their time, so a host that is away keeps none back."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import unsettled_run_events
    board = conn.execute("PRAGMA database_list").fetchone()[2]
    owed = unsettled_run_events(conn, OWED, CAME, time.time() - KEPT_SECONDS)
    # One fetch a run: a stub killed between its two words left one event, and the dispatcher then another.
    for run_id, event in {e.run_id: e for e in owed if e.run_id is not None}.items():
        state = _fetching.setdefault((board, run_id), _Fetch())
        if state.proc is not None:
            if state.proc.poll() is None and time.monotonic() - state.since < FETCH_SECONDS:
                continue
            if how := _ended(state, run_id):
                del _fetching[board, run_id]
                with kb.write_txn(conn):
                    kb._append_event(conn, event.task_id, CAME, {"how": how}, run_id=run_id)
            continue
        if time.monotonic() < state.due or sum(f.proc is not None for f in _fetching.values()) >= FETCHES:
            continue
        said = tempfile.TemporaryFile()
        try:
            proc, why = start(conn, event, said), "its host is in no pool"
        except (OSError, ValueError) as exc:        # no ssh, or a profile that was removed
            proc, why = None, f"{type(exc).__name__}: {exc}"
        if proc is None:
            said.close()
            _again(state, run_id, why)
        else:
            state.proc, state.said, state.since = proc, said, time.monotonic()


def fetch(store: str, ssh: list[str]) -> int:
    """The board's host: read ``store`` of a pool host over the connection ``ssh`` and import it into this process's
    profile. Exit code 0 when every session of it is here now."""
    from hermes_cli.kanban_loop_stub import import_transcript
    got = subprocess.run(ssh, input=json.dumps({"store": store}).encode() + b"\n", stdout=subprocess.PIPE,
                         timeout=SSH_SECONDS)
    if got.returncode:
        print(f"the host ended with exit code {got.returncode}")
        return NO_STORE if got.returncode == NO_STORE else 1
    packed = json.loads(got.stdout.splitlines()[-1])["packed"]      # the last line: a login shell may print before it
    added, present, total = import_transcript(gzip.decompress(base64.b64decode(packed, validate=True)))
    print(f"{added} added, {present} present, of {total} sessions")
    return 0 if added + present == total else 1


def main() -> None:
    """The pool host: the store named on the input, packed, as one line of output."""
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                       # whatever an import prints is not the answer
    store = Path(json.loads(sys.stdin.buffer.readline())["store"])
    if not store.exists():
        sys.exit(NO_STORE)
    with tempfile.TemporaryDirectory(prefix="transcript-home-") as home:
        os.environ["HERMES_HOME"] = home    # an import fills the home it finds: not the run's, which was emptied for space
        from hermes_cli.kanban_loop_remote import pack_store
        out.write(json.dumps({"packed": pack_store(store)}).encode() + b"\n")
    out.close()


if __name__ == "__main__":
    sys.exit(fetch(sys.argv[1], sys.argv[2:]))
