"""``run_workers``: one row per worker process of a run, kept after the process is gone (ontology D3, slice D3-03;
switch ``records.run_workers``).

:func:`record`, :func:`end` and :func:`for_run` are the store. The dispatcher calls the four moments below them:
:func:`started`, :func:`died`, :func:`reaped`, and :func:`end_unstamped` for a process its run never kept a pid of.
In ``on`` the first three write in the transaction of today's event. In ``shadow`` nothing touches the table before
that transaction has committed (:func:`_write`), so no fault of it can cost the board a write.

* ``process_host`` is the machine the process runs on: ``studio`` (the dispatcher's own host, whatever its hostname)
  unless a worker registers itself from another machine. ``exec_host`` is ``task_runs.host``, where its tools run.
* ``exit_code`` is written only on evidence that names the process: the status its own ``Popen`` returned (the object,
  never its pid: a pid is reused), or an exit receipt it signed (:func:`receipt_identity`). A code the run left
  without an owner (an unsigned receipt, the log trailer) stays on the run's events; the row is then ``lost`` with no code.
* It is the exit status, or the signal number when ``exit_reason`` is ``signalled``, as in today's events. On a
  ``reaped`` row, which says who ended the process and not how, a signal is negative (``-15``).
* ``ended_at`` is when the dispatcher saw the process gone. A process can die without writing anything, so a ``live``
  row is no proof of life.
* No row means "none recorded": a run from before the switch, or a board rebuilt from Linear.

``off`` adds nothing to a board: the two indexes come with the first dispatcher tick that finds the switch set.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from hermes_cli import kanban_records as rec
from hermes_cli import record_switch
from hermes_cli.kanban_continuation import STUDIO

NAME = "run_workers"
START_FACTS = ("start_token", "boot_id", "pgid", "sid")
# Exit kind of the crash sweep -> ``exit_reason``; every other kind is a nonzero exit.
_REASONS = {"clean_exit": "clean", "rate_limited": "quota", "signaled": "signalled", "unknown": "lost"}

INDEXES = {"idx_run_workers_task": "run_workers(task_id)",   # a card's hard delete
           "idx_run_workers_live": "run_workers(run_id) WHERE state = 'live'"}   # the sweep
_SPARE_PAGES, _SPARE_BYTES = 4096, 64 << 20
_LOCK_WAIT_MS = 1000       # per try; a board write waits 120 s, but no row is worth holding the dispatcher that long
_SWEEP_SAYS_EVERY = 3600   # seconds; the sweep runs each tick, and a broken table fails it each time

_log = logging.getLogger(__name__)
_CHILDREN: dict[tuple[str, int], subprocess.Popen] = {}   # (task_id, row id) -> the child this process launched
_OWED: dict[tuple[Optional[str], int], "RunWorker"] = {}   # (board file, row id): reaped before its status was seen
_FAILED_AT: dict[Optional[str], float] = {}  # board file -> when a failure was last logged


@dataclass(frozen=True)
class RunWorker:
    id: int
    run_id: int
    task_id: str
    process_host: str
    exec_host: Optional[str]
    pid: int
    fingerprint: str
    start_token: Optional[float]
    boot_id: Optional[str]
    pgid: Optional[int]
    sid: Optional[int]
    recorded_by: str
    claim_lost: int
    reservation_id: Optional[str]
    reservation_via: Optional[str]
    state: str
    exit_code: Optional[int]
    exit_reason: Optional[str]
    spawned_at: int
    ended_at: Optional[int]


# --- store ----------------------------------------------------------------------------------------

def for_run(conn: sqlite3.Connection, run_id: int) -> list[RunWorker]:
    """The run's processes, oldest first. ``[]``: none recorded. A failed read raises ``RecordsUnreadable``."""
    try:
        cur = conn.execute("SELECT * FROM run_workers WHERE run_id = ? ORDER BY id", (run_id,))
        names = [c[0] for c in cur.description]
        rows: list[dict[str, Any]] = [dict(zip(names, row)) for row in cur]
        for row in rows:
            row["fingerprint"] = str(row["fingerprint"])   # a blob would break every comparison
        return [rec.typed(RunWorker, row.keys(), row.values()) for row in rows]
    except sqlite3.Error as exc:
        raise rec.RecordsUnreadable(f"kanban records: run_workers of run {run_id}: {exc}") from exc


def _same_process(a: str, b: str) -> bool:
    """Two fingerprints of one pid name one process. The launcher and the worker each read it, and a clock step
    between the two reads moves it (``_fingerprints_agree``). An unverified one proves nothing."""
    from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT, _fingerprints_agree

    return a == b or (UNVERIFIED_WORKER_FINGERPRINT not in (a, b) and _fingerprints_agree(a, b))


def record(conn: sqlite3.Connection, *, run_id: int, task_id: str, process_host: str, exec_host: Optional[str],
           pid: int, fingerprint: Optional[str], recorded_by: str, claim_lost: bool = False, **evidence: Any) -> int:
    """Row id. The launcher and the worker may both record one process, in either order: the first row stands, and
    the second call only fills what it left empty."""
    from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT as unverified

    fingerprint = str(fingerprint or unverified)
    for have in for_run(conn, run_id):
        # A live row of the same run and pid is this process when either side could not read a fingerprint.
        if have.pid == pid and (_same_process(have.fingerprint, fingerprint)
                                or (have.state == "live" and unverified in (have.fingerprint, fingerprint))):
            fill = {"exec_host": exec_host, **evidence}
            conn.execute(f"UPDATE run_workers SET {', '.join(f'{c} = COALESCE({c}, ?)' for c in fill)}, "
                         "claim_lost = MAX(claim_lost, ?), fingerprint = ? WHERE id = ?",
                         (*fill.values(), int(claim_lost),
                          fingerprint if have.fingerprint == unverified else have.fingerprint, have.id))
            return have.id
    row = {"run_id": run_id, "task_id": task_id, "process_host": process_host, "exec_host": exec_host, "pid": pid,
           "fingerprint": fingerprint, "recorded_by": recorded_by, "claim_lost": int(claim_lost), "state": "live",
           "spawned_at": int(time.time()), **evidence}
    return int(conn.execute(f"INSERT INTO run_workers ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                            tuple(row.values())).lastrowid or 0)


def _live(conn: sqlite3.Connection, run_id: int, pid: int, fingerprint: Optional[str]) -> Optional[RunWorker]:
    return next((w for w in for_run(conn, run_id) if w.pid == pid and w.state == "live"
                 and _same_process(w.fingerprint, str(fingerprint))), None)


def _close(conn: sqlite3.Connection, row_id: int, exit_reason: str, exit_code: Optional[int]) -> None:
    """The first end stands: the sweep reads its row before it holds the write lock."""
    conn.execute("UPDATE run_workers SET state = 'ended', exit_reason = ?, exit_code = ?, ended_at = ? "
                 "WHERE id = ? AND state = 'live'",
                 (exit_reason, exit_code, int(time.time()), row_id))


def end(conn: sqlite3.Connection, *, run_id: int, pid: int, fingerprint: Optional[str], exit_reason: str,
        exit_code: Optional[int] = None) -> bool:
    """False: no live row for that process. The fingerprint must match: a run can meet one pid twice."""
    have = _live(conn, run_id, pid, fingerprint)
    if have is not None:
        _close(conn, have.id, exit_reason, exit_code)
    return have is not None


def _leave_room(conn: sqlite3.Connection) -> None:
    """Raise when the board file is near its page limit or its disk near full: a row may not take the last pages the
    board's next write needs."""
    path = _file(conn)
    limit, used, free = (conn.execute(f"PRAGMA {p}").fetchone()[0]
                         for p in ("max_page_count", "page_count", "freelist_count"))
    if limit - used + free < _SPARE_PAGES or (
            path and shutil.disk_usage(os.path.dirname(path)).free < _SPARE_BYTES):
        raise sqlite3.OperationalError("the board file or its disk is almost full")


def _file(conn: sqlite3.Connection) -> Optional[str]:
    from hermes_cli.kanban_db_connect import _main_db_file

    return _main_db_file(conn)


@contextlib.contextmanager
def _own_txn(conn: sqlite3.Connection) -> Iterator[None]:
    """A transaction with nothing of the board's in it, and a short wait for its lock."""
    from hermes_cli import kanban_db as kb

    waits = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout = {_LOCK_WAIT_MS}")
    try:
        with kb.write_txn(conn):
            _leave_room(conn)
            yield
    finally:
        conn.execute(f"PRAGMA busy_timeout = {waits}")


def _write(conn: sqlite3.Connection, rows: Callable[[], object], compare: Callable[[], object] = lambda: None) -> None:
    """``on``: ``rows`` in the caller's transaction, and a failure fails it. ``shadow``: in a transaction of its own
    once the caller's has committed. A savepoint is not enough: SQLite answers some faults (a full disk, an I/O error,
    a damaged page) by dropping the whole transaction. A failure logs one line; ``compare`` runs after a success."""
    from hermes_cli.kanban_db_connect import on_commit

    if record_switch.mode(NAME) != "shadow":
        rec.write(conn, NAME, rows)
        return

    def after() -> None:
        try:
            with _own_txn(conn):
                rows()
        except Exception as exc:  # health: allow BLE001 -- shadow only reports
            _FAILED_AT[_file(conn)] = time.monotonic()
            _log.warning("kanban records: %s failed in shadow, its rows are rolled back (%s: %s)",
                         NAME, type(exc).__name__, exc)
            return
        compare()
    on_commit(conn, after)


# --- what a start leaves --------------------------------------------------------------------------

def process_group_evidence(pid: int) -> dict[str, Any]:
    """``{ppid, pgid, sid}`` of a live ``pid``, read without forking.

    Stamped on the ``spawned`` event so a later cohort death can say which
    process group/session the dead workers lived in. Missing keys = unreadable.
    """
    out: dict[str, Any] = {}
    for key, read in (("pgid", getattr(os, "getpgid", None)), ("sid", getattr(os, "getsid", None))):
        if read is not None:
            with contextlib.suppress(OSError):
                out[key] = read(int(pid))
    with contextlib.suppress(Exception):
        import psutil

        out["ppid"] = psutil.Process(int(pid)).ppid()
    return out


def start_facts(pid: int, started_at: str) -> dict[str, Any]:
    """What identifies a process at its start: the ``spawned`` event's payload."""
    from hermes_cli import kanban_db as kb

    facts: dict[str, Any] = {"pid": int(pid), "started_at": started_at}
    start_token = kb._pid_start_token(int(pid))
    if start_token is not None:
        facts["start_token"] = start_token
        boot_id = kb._boot_id()
        if boot_id:
            facts["boot_id"] = boot_id
    # Process group / session / parent at spawn: a cohort death names the
    # group its members lived in and who else was still in it (t_5c37ab9d).
    facts.update(process_group_evidence(int(pid)))
    return facts


def _reservation(conn: sqlite3.Connection, task_id: str, run_id: int) -> dict[str, Optional[str]]:
    """The reservation as the run's events name it: ``worker_allocated`` or ``local_admitted``, then every replacement
    (also after the start door took the lease over)."""
    from hermes_cli import kanban_headroom as kh

    row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind IN (?, ?, ?) "
                       "ORDER BY id DESC LIMIT 1", (task_id, run_id, *kh.RESERVATION_READ_KINDS)).fetchone()
    said = json.loads(row[0] or "{}") if row else {}
    rid, via = said.get(kh.RESERVATION_KEY), said.get(kh.RESERVATION_VIA_KEY)
    if rid and via == kh.VIA_ALLOC_CLIENT:
        rid = kh._replaced_rid(conn, task_id, run_id, rid)
    return {"reservation_id": rid, "reservation_via": via}


def started(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], facts: dict, *, recorded_by: str,
            claim_lost: bool = False) -> None:
    """``facts``: :func:`start_facts`; a worker that records itself passes its pid and ``started_at``."""
    if run_id is None:
        return
    pid = int(facts["pid"])
    child = _launched_child(pid, task_id, int(run_id))

    def rows() -> None:
        from hermes_cli import kanban_db as kb

        lock, exec_host = conn.execute("SELECT claim_lock, host FROM task_runs WHERE id = ?", (run_id,)).fetchone()
        seen, here, process_host = facts, kb._host_prefix(), STUDIO
        if recorded_by == "worker":
            seen = start_facts(facts["pid"], facts["started_at"])
            if lock and not lock.startswith(here):   # claimed by a dispatcher on another machine
                process_host = here[:-1]
        row_id = record(conn, run_id=int(run_id), task_id=task_id, process_host=process_host, exec_host=exec_host,
                        pid=pid, fingerprint=seen["started_at"], recorded_by=recorded_by, claim_lost=claim_lost,
                        **{k: seen.get(k) for k in START_FACTS}, **_reservation(conn, task_id, int(run_id)))
        if child is not None:
            _CHILDREN[task_id, row_id] = child
            if len(_CHILDREN) > 4096:
                del _CHILDREN[next(iter(_CHILDREN))]
    _write(conn, rows)


def _launched_child(pid: int, task_id: str, run_id: int) -> Optional[subprocess.Popen]:
    """The child ``_default_spawn`` retained at ``pid``, when it was launched for this run."""
    from hermes_cli import kanban_db as kb

    with kb._worker_processes_lock:
        launched_for = kb._worker_identities.get(pid, (None, None))[:2]
        return kb._worker_processes.get(pid) if launched_for == (task_id, run_id) else None


def reservation_replaced(conn: sqlite3.Connection, run_id: int, old: str, new: str) -> None:
    """The run's lease was re-admitted under a new id. Call it in the transaction that appends the event, before the
    event. A row that missed an earlier replacement (the switch was off then) is found by where its id leads now."""
    from hermes_cli import kanban_headroom as kh

    def rows() -> None:
        for w in for_run(conn, run_id):
            # In shadow this runs after the commit, so the event of this replacement already leads to ``new``.
            if w.reservation_id and kh._replaced_rid(conn, w.task_id, run_id, w.reservation_id) in (old, new):
                conn.execute("UPDATE run_workers SET reservation_id = ? WHERE id = ?", (new, w.id))
    _write(conn, rows)


# --- what an end leaves ---------------------------------------------------------------------------

def receipt_identity() -> dict[str, Any]:
    """What this worker process signs its exit receipt with. ``{}``: switch off, or it cannot read its own identity.
    Never raises: it runs while the worker exits."""
    try:
        if record_switch.mode(NAME) == "off":
            return {}
        from hermes_cli.kanban_db_dispatch import _process_fingerprint

        started_at = _process_fingerprint(os.getpid())
        return {"process": {"pid": os.getpid(), "started_at": started_at}} if started_at else {}
    except Exception:  # health: allow BLE001 -- an unsigned receipt still says how the run ended
        _log.warning("kanban records: exit receipt not signed", exc_info=True)
        return {}


def _child_status(w: RunWorker) -> Optional[int]:
    """What the ``Popen`` of ``w`` returned; None: not this process's child, or no status yet."""
    from hermes_cli import kanban_db as kb

    child = _CHILDREN.get((w.task_id, w.id))
    if child is None or child.pid != w.pid:   # a row id is given out again when its commit failed
        return None
    with kb._worker_processes_lock:   # out of the registry: whoever took it out reaps it (``_stop_own_spawn``)
        return child.poll() if kb._worker_processes.get(w.pid) is child else child.returncode


def _exit_seen(conn: sqlite3.Connection, w: RunWorker) -> tuple[str, Optional[int]]:
    """``(kind, code)`` of the gone process ``w``, from evidence that names it; else ``("unknown", None)``."""
    from hermes_cli.kanban_db_dispatch import _exit_code_kind
    from hermes_cli.kanban_worker_exit import exit_file, read_signed_exit

    status = _child_status(w)
    if status is not None and status < 0:   # a receipt is written before the exit: the signal came after it
        return "signaled", -status
    path = _file(conn)
    signed = read_signed_exit(exit_file(Path(path), w.task_id, w.run_id)) if path else None
    if signed is not None and signed[0] == w.pid and _same_process(signed[1], w.fingerprint):
        code, by_signal = signed[2:]
        return ("signaled", code - 128) if by_signal else _exit_code_kind(code)
    return ("unknown", None) if status is None else _exit_code_kind(status)


def died(conn: sqlite3.Connection, run_id: Optional[int], pid: int, fingerprint, kind: str, code: Optional[int], *,
         protocol_violation: bool = False) -> None:
    """The crash sweep classified a dead worker as ``kind`` / ``code``. It reads the run and the pid, so its verdict is
    the row's only when :func:`_exit_seen` has the same code from the process itself."""
    if run_id is None:
        return

    def rows() -> None:
        w = _live(conn, run_id, pid, fingerprint)
        if w is None:
            return
        seen, own = _exit_seen(conn, w)
        same = own is not None and own == code
        reason = "protocol_violation" if same and protocol_violation else _REASONS.get(kind if same else seen, "nonzero")
        _close(conn, w.id, reason, own)
    _write(conn, rows)


def _end_gone(conn: sqlite3.Connection, w: RunWorker, *, killed: bool = False) -> None:
    kind, code = _exit_seen(conn, w)
    if not killed:
        _close(conn, w.id, _REASONS.get(kind, "nonzero"), code)
        return
    _close(conn, w.id, "reaped", _signed(kind, code))
    if code is None and (w.task_id, w.id) in _CHILDREN:
        _OWED[_file(conn), w.id] = w


def _signed(kind: str, code: Optional[int]) -> Optional[int]:
    return -code if kind == "signaled" and code is not None else code


def _collect_owed(conn: sqlite3.Connection) -> None:
    """Fill in the status of a reaped process that was not to be had when its row ended. Once: never over a code."""
    path = _file(conn)
    for key, w in [(k, w) for k, w in _OWED.items() if k[0] == path]:
        kind, code = _exit_seen(conn, w)
        if code is not None:
            with _own_txn(conn):
                conn.execute("UPDATE run_workers SET exit_code = ? WHERE id = ? AND exit_reason = 'reaped' "
                             "AND exit_code IS NULL", (_signed(kind, code), w.id))
        if code is not None or (w.task_id, w.id) not in _CHILDREN:
            del _OWED[key]


def reaped(conn: sqlite3.Connection, run, *, killed: Callable[[], bool]) -> None:
    """The worker of closed ``run`` (a ``task_runs`` row, read before its pid is cleared) is gone. ``killed``: by the
    reaper."""
    task_id, run_id, pid, fingerprint = run["task_id"], run["id"], int(run["worker_pid"]), run["worker_started_at"]

    def rows() -> None:
        w = _live(conn, run_id, pid, fingerprint)
        if w is not None:
            _end_gone(conn, w, killed=killed())

    def compare() -> None:
        try:
            _compare_run(conn, task_id, run_id, pid, str(fingerprint))
        except Exception as exc:  # health: allow BLE001 -- shadow only reports
            _log.warning("kanban records: %s of run %s not compared (%s: %s)", NAME, run_id, type(exc).__name__, exc)
    _write(conn, rows, compare)


def end_unstamped(conn: sqlite3.Connection, *, before: int) -> None:
    """End the live rows of runs closed by ``before`` that :func:`reaped` does not reach: a late spawn, a worker that
    lost its run, a run closed with its pid cleared or claimed on another machine. Nothing is signalled. A process
    that still runs here keeps its row; one on another machine cannot be seen, so its row ends with its run. Never
    raises: the next tick tries again."""
    if record_switch.mode(NAME) == "off":
        return
    path = _file(conn)
    try:
        _sweep(conn, before)
    except Exception as exc:  # health: allow BLE001 -- bookkeeping never costs the tick
        now = time.monotonic()
        if now - _FAILED_AT.get(path, float("-inf")) >= _SWEEP_SAYS_EVERY:
            _FAILED_AT[path] = now
            _log.warning("kanban records: %s of closed runs not ended (%s: %s)", NAME, type(exc).__name__, exc)


def _sweep(conn: sqlite3.Connection, before: int) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _worker_alive

    have = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' "
                                             "AND tbl_name = 'run_workers'")}
    if not have.issuperset(INDEXES):
        with _own_txn(conn):
            for name, on in INDEXES.items():
                conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")
    _collect_owed(conn)
    mine = kb._host_prefix()
    left = conn.execute(
        "SELECT w.id, w.run_id, w.process_host, COALESCE(r.claim_lock, ''), "
        "r.worker_pid IS w.pid AND r.worker_started_at IS NOT NULL "
        "FROM run_workers w LEFT JOIN task_runs r ON r.id = w.run_id "
        "WHERE w.state = 'live' AND (r.id IS NULL OR r.ended_at <= ?)", (before,)).fetchall()
    for row_id, run_id, process_host, lock, stamped in left:
        ours = lock.startswith(mine)
        if ours and stamped:
            continue   # the reaper's
        w = next(w for w in for_run(conn, run_id) if w.id == row_id)
        here = process_host == mine[:-1] or (process_host == STUDIO and (ours or not lock))
        if here and _worker_alive(w.pid, w.fingerprint):
            continue
        with _own_txn(conn):
            _end_gone(conn, w)


# --- read -----------------------------------------------------------------------------------------

def _mismatch(run_id: int, pid: int, field: str, old: Any, new: Any) -> None:
    if old != new:
        _log.warning("record_mismatch name=%s key=%s:%s field=%s old=%r new=%r", NAME, run_id, pid, field, old, new)


def _compare_run(conn: sqlite3.Connection, task_id: str, run_id: int, pid: int, fingerprint: str) -> None:
    rows = for_run(conn, run_id)
    if not rows:
        return   # none recorded: the run started before the switch
    row = next((w for w in rows if w.pid == pid and _same_process(w.fingerprint, fingerprint)), None)
    if row is None:
        from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT

        if fingerprint == UNVERIFIED_WORKER_FINGERPRINT:   # the run's own reading failed: nothing to compare
            return
        _mismatch(run_id, pid, "fingerprint", fingerprint, [w.fingerprint for w in rows if w.pid == pid])
        return
    _mismatch(run_id, pid, "exec_host", conn.execute("SELECT host FROM task_runs WHERE id = ?",
                                                     (run_id,)).fetchone()[0], row.exec_host)
    for field, old in _reservation(conn, task_id, run_id).items():
        _mismatch(run_id, pid, field, old, getattr(row, field))
    # The crash sweep's event of this process, when it wrote one: the only events that name a pid and its claimer.
    booked = conn.execute("SELECT json_extract(payload, '$.exit_code') FROM task_events WHERE task_id = ? "
                          "AND run_id = ? AND json_valid(payload) AND json_extract(payload, '$.pid') = ? "
                          "AND json_extract(payload, '$.claimer') IS NOT NULL ORDER BY id DESC LIMIT 1",
                          (task_id, run_id, pid)).fetchone()
    if booked is not None and row.exit_code is not None:   # the event may carry a code without an owner
        _mismatch(run_id, pid, "exit_code", booked[0], row.exit_code)


def _spawned_group(conn: sqlite3.Connection, task_id: str, run_id: int, pid: int) -> Optional[int]:
    """The pgid the run's ``spawned`` event recorded for ``pid``, if any."""
    for (text,) in conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
                                "AND kind = 'spawned' ORDER BY id DESC", (task_id, run_id)):
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            payload = json.loads(text or "{}")
            if int(payload.get("pid", -1)) == pid and payload.get("pgid") is not None:
                return int(payload["pgid"])
    return None


def spawn_group(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], pid: int) -> Optional[int]:
    """The process group a run's worker started in, if recorded."""
    if run_id is None:
        return None
    run_id, pid = int(run_id), int(pid)
    mode = record_switch.mode(NAME)
    if mode == "on":
        rows = [w for w in for_run(conn, run_id) if w.pid == pid]
        if rows:
            return rows[-1].pgid
    old = _spawned_group(conn, task_id, run_id, pid)
    if mode == "shadow":
        from hermes_cli.kanban_db_connect import on_commit

        def compare() -> None:
            # An unreadable table is not logged here: the crash sweep's own row write, just after this, says it.
            with contextlib.suppress(rec.RecordsUnreadable):
                for row in [w for w in for_run(conn, run_id) if w.pid == pid][-1:]:
                    _mismatch(run_id, pid, "pgid", old, row.pgid)
        on_commit(conn, compare)   # the crash sweep calls this inside its board write
    return old


Reserved = tuple[str, Optional[str]]   # (reservation id, via), as kanban_headroom.run_reservation returns


def _reserving(conn: sqlite3.Connection, task_id: str, run_id: int) -> Optional[tuple[int, Reserved]]:
    """``(pid, reservation)`` of the run's newest row that names one. None: the run started before the switch, or holds
    no lease. A replacement whose row update was lost (shadow, or the switch was off then) is still followed."""
    from hermes_cli import kanban_headroom as kh

    row = next((w for w in reversed(for_run(conn, run_id)) if w.reservation_id), None)
    if row is None or row.reservation_id is None:
        return None
    if row.reservation_via != kh.VIA_ALLOC_CLIENT:
        return row.pid, (row.reservation_id, None)
    return row.pid, (kh._replaced_rid(conn, task_id, run_id, row.reservation_id), kh.VIA_ALLOC_CLIENT)


def run_reservation(conn: sqlite3.Connection, task_id: str,
                    run_id: int) -> Optional[tuple[Optional[str], Optional[str]]]:
    """``on``: the reservation the run's row names. None: ask the event. ``(None, None)``: the row could not be read,
    so the lease is kept and lapses at its timeout."""
    if record_switch.mode(NAME) != "on":
        return None
    try:
        found = _reserving(conn, task_id, run_id)
    except rec.RecordsUnreadable as exc:
        _log.warning("kanban pool: reservation of %s run %s not read, its lease is kept: %s", task_id, run_id, exc)
        return None, None
    return found and found[1]


def compare_reservation(conn: sqlite3.Connection, task_id: str, run_id: int,
                        old: tuple[Optional[str], Optional[str]]) -> None:
    """``shadow``: log where the run's row differs from ``old``, what its events say. After the caller's commit. A run
    with rows of which none names a reservation differs too; a run without a row started before the switch."""
    if record_switch.mode(NAME) != "shadow":
        return
    from hermes_cli.kanban_db_connect import on_commit

    def compare() -> None:
        with contextlib.suppress(rec.RecordsUnreadable):   # the row's writers and the sweep say it
            found = _reserving(conn, task_id, run_id)
            if found is not None:
                pid, new = found
                _mismatch(run_id, pid, "reservation_id", old[0], new[0])
                _mismatch(run_id, pid, "reservation_via", old[1], new[1])
                return
            for row in for_run(conn, run_id)[-1:]:
                _mismatch(run_id, row.pid, "reservation_id", old[0], None)
    on_commit(conn, compare)


def running_reservations(conn: sqlite3.Connection,
                         by_event: list[tuple[str, str, Optional[str]]]) -> list[tuple[str, str, Optional[str]]]:
    """``(task_id, reservation id, via)`` of every running card, for the renewal. ``by_event``: the same from the
    events. ``on``: a card's row replaces its event. A row that cannot be read leaves the event's answer: for a live
    run, keeping the lease means renewing it."""
    mode = record_switch.mode(NAME)
    if mode == "off":
        return by_event
    said = {tid: (rid, via) for tid, rid, via in by_event}
    named: dict[str, Reserved] = {}
    for tid, run_id in conn.execute(
            "SELECT id, current_run_id FROM tasks t WHERE status = 'running' AND current_run_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = t.id AND e.run_id = t.current_run_id "
            "AND e.kind = 'door_authorized')").fetchall():   # the door owns that lease
        if mode == "shadow":
            compare_reservation(conn, tid, run_id, said.get(tid, (None, None)))
            continue
        try:
            found = _reserving(conn, tid, run_id)
        except rec.RecordsUnreadable as exc:
            _log.warning("kanban pool: reservation of running %s not read, its event is used: %s", tid, exc)
            continue
        if found is not None:
            named[tid] = found[1]
    return [e for e in by_event if e[0] not in named] + [(tid, rid, via) for tid, (rid, via) in named.items()]


def last_pool_host(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """``on``: the pool host of the card's latest run that had a worker on one, from ``task_runs.host``. None: ask the
    event."""
    return _run_pool_host(conn, task_id) if record_switch.mode(NAME) == "on" else None


def compare_pool_host(conn: sqlite3.Connection, task_id: str, old: Optional[str]) -> None:
    """``shadow``: log where :func:`last_pool_host` would differ from ``old``, the host of the newest placement event.
    Meant to differ: a run placed on a host where no worker started has the event, and its row names no host. A run on
    the Studio is no difference: it writes no placement event, and its row is passed over."""
    if record_switch.mode(NAME) != "shadow":
        return
    try:
        new = _run_pool_host(conn, task_id)
    except sqlite3.Error as exc:
        _log.warning("kanban records: last pool host of %s not compared: %s", task_id, exc)
        return
    if old != new:
        _log.warning("record_mismatch name=%s key=%s field=last_pool_host old=%r new=%r", NAME, task_id, old, new)


def _run_pool_host(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    from hermes_cli.kanban_placement_reasons import RUN_HOST_SQL

    row = conn.execute(f"SELECT {RUN_HOST_SQL} AS h FROM task_runs r WHERE r.task_id = ? AND h <> '{STUDIO}' "
                       "ORDER BY r.id DESC LIMIT 1", (task_id,)).fetchone()
    return row[0] if row else None
