"""``run_workers``: one row per worker process of a run, kept after the process is gone (ontology D3, slice D3-03;
switch ``records.run_workers``).

:func:`record`, :func:`end` and :func:`for_run` are the store. The dispatcher calls the four moments below them, each
inside the transaction that writes today's event: :func:`started`, :func:`died`, :func:`reaped`, and
:func:`end_unstamped` for a process its run never kept a pid of.

* ``process_host`` is the machine the process runs on: ``studio`` (the dispatcher's own host, whatever its hostname)
  unless a worker registers itself from another machine. ``exec_host`` is ``task_runs.host``, where its tools run.
* ``exit_code`` is what today's events carry: the exit status, or the signal number when ``exit_reason`` is
  ``signalled``. NULL: nothing saw it.
* ``ended_at`` is when the dispatcher saw the process gone. A process can die without writing anything, so a ``live``
  row is no proof of life.
* No row means "none recorded": a run from before the switch, or a board rebuilt from Linear.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from hermes_cli import kanban_records as rec
from hermes_cli import record_switch
from hermes_cli.kanban_continuation import STUDIO

NAME = "run_workers"
START_FACTS = ("start_token", "boot_id", "pgid", "sid")
EVIDENCE = (*START_FACTS, "reservation_id", "reservation_via")
# Exit kind of the crash sweep -> ``exit_reason``; every other kind is a nonzero exit.
_REASONS = {"clean_exit": "clean", "rate_limited": "quota", "signaled": "signalled", "unknown": "lost"}

_log = logging.getLogger(__name__)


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
        return [RunWorker(**dict(zip(names, row))) for row in cur]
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

    unknown = set(evidence) - set(EVIDENCE)
    if unknown:
        raise TypeError(f"unknown worker evidence: {', '.join(sorted(unknown))}")
    fingerprint = str(fingerprint or unverified)
    for have in for_run(conn, run_id):
        # A live row of the same run and pid is this process when either side could not read a fingerprint.
        if have.pid == pid and (_same_process(have.fingerprint, fingerprint)
                                or (have.state == "live" and unverified in (have.fingerprint, fingerprint))):
            fill = {"exec_host": exec_host, **evidence}
            conn.execute(f"UPDATE run_workers SET {', '.join(f'{c} = COALESCE({c}, ?)' for c in fill)}, "
                         "claim_lost = MAX(claim_lost, ?) WHERE id = ?", (*fill.values(), int(claim_lost), have.id))
            return have.id
    row = {"run_id": run_id, "task_id": task_id, "process_host": process_host, "exec_host": exec_host, "pid": pid,
           "fingerprint": fingerprint, "recorded_by": recorded_by, "claim_lost": int(claim_lost), "state": "live",
           "spawned_at": int(time.time()), **evidence}
    return int(conn.execute(f"INSERT INTO run_workers ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                            tuple(row.values())).lastrowid or 0)


def end(conn: sqlite3.Connection, *, run_id: int, pid: int, fingerprint: Optional[str], exit_reason: str,
        exit_code: Optional[int] = None) -> bool:
    """False: no live row for that process. The fingerprint must match: a run can meet one pid twice."""
    for have in for_run(conn, run_id):
        if have.pid == pid and have.state == "live" and _same_process(have.fingerprint, str(fingerprint)):
            conn.execute("UPDATE run_workers SET state = 'ended', exit_reason = ?, exit_code = ?, ended_at = ? "
                         "WHERE id = ?", (exit_reason, exit_code, int(time.time()), have.id))
            return True
    return False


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
    """The reservation as the run's ``worker_allocated`` or ``local_admitted`` event names it (also after the start
    door took the lease over, and before any replacement: ``kanban_headroom.run_reservation`` applies those)."""
    from hermes_cli import kanban_headroom as kh

    row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind IN (?, ?, ?) "
                       "ORDER BY id DESC LIMIT 1", (task_id, run_id, *kh.RESERVATION_READ_KINDS)).fetchone()
    said = json.loads(row[0] or "{}") if row else {}
    return {"reservation_id": said.get(kh.RESERVATION_KEY), "reservation_via": said.get(kh.RESERVATION_VIA_KEY)}


def started(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], facts: dict, *, recorded_by: str,
            claim_lost: bool = False) -> None:
    """``facts``: :func:`start_facts`; a worker that records itself passes its pid and ``started_at``."""
    if run_id is None:
        return

    def rows() -> None:
        from hermes_cli import kanban_db as kb

        lock, exec_host = conn.execute("SELECT claim_lock, host FROM task_runs WHERE id = ?", (run_id,)).fetchone()
        seen, here, process_host = facts, kb._host_prefix(), STUDIO
        if recorded_by == "worker":
            seen = start_facts(facts["pid"], facts["started_at"])
            if lock and not lock.startswith(here):   # claimed by a dispatcher on another machine
                process_host = here[:-1]
        record(conn, run_id=int(run_id), task_id=task_id, process_host=process_host, exec_host=exec_host,
               pid=seen["pid"], fingerprint=seen["started_at"], recorded_by=recorded_by, claim_lost=claim_lost,
               **{k: seen.get(k) for k in START_FACTS}, **_reservation(conn, task_id, int(run_id)))
    rec.write(conn, NAME, rows)


# --- what an end leaves ---------------------------------------------------------------------------

def died(conn: sqlite3.Connection, run_id: Optional[int], pid: int, fingerprint, kind: str, code: Optional[int], *,
         protocol_violation: bool = False) -> None:
    """The crash sweep classified a dead worker as ``kind`` / ``code``."""
    if run_id is not None:
        reason = "protocol_violation" if protocol_violation else _REASONS.get(kind, "nonzero")
        rec.write(conn, NAME, lambda: end(conn, run_id=run_id, pid=pid, fingerprint=fingerprint, exit_reason=reason,
                                          exit_code=code))


def _exit_seen(conn: sqlite3.Connection, task_id: str, run_id: int, pid: int,
               board: Optional[str]) -> tuple[str, Optional[int]]:
    """``(kind, code)`` of a gone process of a closed run. The run's receipt speaks for a process only when the run
    had one, and the card's log only when no later run wrote to it."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    if len(for_run(conn, run_id)) != 1:
        return kbd._classify_worker_exit(pid)
    kind, code = kb._classify_run_exit(conn, task_id, run_id, pid)
    if kind == "unknown" and conn.execute("SELECT 1 FROM task_runs WHERE task_id = ? AND id > ? "
                                          "AND no_worker_class IS NULL", (task_id, run_id)).fetchone() is None:
        logged = kbd._worker_log_exit_code(task_id, board=board)
        if logged is not None:
            return kbd._exit_code_kind(logged)
    return kind, code


def _end_gone(conn, task_id: str, run_id: int, pid: int, fingerprint, killed: bool, board: Optional[str]) -> None:
    kind, code = _exit_seen(conn, task_id, run_id, pid, board)
    end(conn, run_id=run_id, pid=pid, fingerprint=fingerprint, exit_code=code,
        exit_reason="reaped" if killed else _REASONS.get(kind, "nonzero"))


def reaped(conn: sqlite3.Connection, run, *, killed: Callable[[], bool], board: Optional[str]) -> None:
    """The worker of closed ``run`` (a ``task_runs`` row) is gone. Call it before the run's pid is cleared: that is
    the last moment the old source and the row can be compared. ``killed``: by the reaper."""
    if record_switch.mode(NAME) == "off":
        return
    task_id, run_id, pid, fingerprint = run["task_id"], run["id"], int(run["worker_pid"]), run["worker_started_at"]
    rec.write(conn, NAME, lambda: _end_gone(conn, task_id, run_id, pid, fingerprint, killed(), board))
    if record_switch.mode(NAME) == "shadow":
        with _shadow_read(run_id):
            _compare_run(conn, task_id, run_id, pid, str(fingerprint))


def end_unstamped(conn: sqlite3.Connection, *, before: int, board: Optional[str]) -> None:
    """End the live rows of closed runs that do not name the process: a late spawn, a worker that lost its run, a run
    closed with its pid cleared. Nothing is signalled, and a process that still runs keeps its row."""
    if record_switch.mode(NAME) == "off":
        return
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _worker_alive

    here = kb._host_prefix()
    left = conn.execute(
        "SELECT w.task_id, w.run_id, w.pid, w.fingerprint, r.claim_lock FROM run_workers w "
        "JOIN task_runs r ON r.id = w.run_id WHERE w.state = 'live' AND w.process_host = ? AND r.ended_at <= ? "
        "AND (r.worker_pid IS NOT w.pid OR r.worker_started_at IS NULL)", (STUDIO, before)).fetchall()
    for task_id, run_id, pid, fingerprint, lock in left:
        if (lock and not lock.startswith(here)) or _worker_alive(pid, fingerprint):
            continue
        with kb.write_txn(conn):
            rec.write(conn, NAME, lambda: _end_gone(conn, task_id, run_id, pid, fingerprint, False, board))


# --- read -----------------------------------------------------------------------------------------

def _mismatch(run_id: int, pid: int, field: str, old: Any, new: Any) -> None:
    if old != new:
        _log.warning("record_mismatch name=%s key=%s:%s field=%s old=%r new=%r", NAME, run_id, pid, field, old, new)


@contextlib.contextmanager
def _shadow_read(run_id: int):
    """A comparison never costs the caller its work."""
    try:
        yield
    except Exception as exc:  # health: allow BLE001 -- shadow only reports
        _log.warning("kanban records: %s of run %s not compared (%s: %s)", NAME, run_id, type(exc).__name__, exc)


def _compare_run(conn: sqlite3.Connection, task_id: str, run_id: int, pid: int, fingerprint: str) -> None:
    rows = for_run(conn, run_id)
    if not rows:
        return   # none recorded: the run started before the switch
    row = next((w for w in rows if w.pid == pid and _same_process(w.fingerprint, fingerprint)), None)
    if row is None:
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
    if booked is not None:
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
    mode = record_switch.mode(NAME)
    if mode == "on":
        rows = [w for w in for_run(conn, run_id) if w.pid == pid]
        if rows:
            return rows[-1].pgid
    old = _spawned_group(conn, task_id, run_id, pid)
    if mode == "shadow":
        with _shadow_read(run_id):
            for row in [w for w in for_run(conn, run_id) if w.pid == pid][-1:]:
                _mismatch(run_id, pid, "pgid", old, row.pgid)
    return old
