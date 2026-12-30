"""One row per run a cron job owes: the ``occurrences`` table of ``cron/runtime_state.db``
(docs/ontology/a1-providers-messages-cron.md, section 9; the table is in ``runtime_state._SCHEMA``).

Writers take the open occurrence transaction under the jobs lock. The slot mirror follows the
committed job fields; active_row reads that mirror for the on-mode planners. Nothing here commits.

``owner`` names one acquisition, not one scheduler: ``claim_owner()``, taken new for each claim, in the form of
``fire_claim["by"]`` (``cron.jobs._machine_id()``, then a random token). The first part says which scheduler has the
row. The token is what ``move(owner=...)`` checks: one process can claim a row again after losing it, and two can carry
one ``HERMES_MACHINE_ID``. A claim only ever takes a ``due`` row, so of two schedulers on one store one wins. That
covers one database file. Computers do not share the file: between them ``runs_on.rows_for_this_host`` drops the other
computer's jobs before the due scan, and a caller must not plan or claim an occurrence of a job it dropped.

``lease_until`` is not enforced here. A scheduler that finds a dead owner's claim reads it and moves it back to
``due`` in one transaction; it is then free to claim.

Failures: ``LedgerUnavailable`` when the store cannot be read, never an empty answer. A full or read-only disk keeps
its ``sqlite3`` error, which ``_runtime_txn`` turns into the OSError that store health works from.
"""

from __future__ import annotations

import contextlib
import secrets
import sqlite3
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Iterator, Literal, Optional

from cron.occurrences import LedgerUnavailable, scheduled_instant

Cause = Literal["schedule", "manual", "catch_up", "retry", "requeue", "replay"]
State = Literal["due", "claimed", "running", "held", "interrupted", "done", "missed", "cancelled"]
HoldReason = Literal["quota", "unreachable", "spread", "dispatch"]

_CLOSED = ("done", "missed", "cancelled")
_IS_OPEN = "state IN ('due','claimed','running','held','interrupted')"  # as idx_occ_open spells it


@dataclass(frozen=True)
class Occurrence:
    """One row; the fields are the table's columns. Instants are UTC ISO text, so they sort as text."""

    id: str
    job_id: str
    due_at: str
    cause: Cause
    state: State
    not_before: Optional[str]
    hold_reason: Optional[HoldReason]
    owner: Optional[str]
    lease_until: Optional[str]
    attempt: int
    retry_of: Optional[str]
    execution_id: Optional[str]
    prompt: Optional[str]
    schedule_key: str
    created_at: str
    updated_at: str


_COLUMNS = ", ".join(f.name for f in fields(Occurrence))


@contextlib.contextmanager
def _store_errors() -> Iterator[None]:
    try:
        yield
    except sqlite3.IntegrityError:
        raise  # the store was read, and refused the row
    except sqlite3.Error as exc:
        from cron.jobs import _unwritable_store_error  # cron.jobs will import this module

        if _unwritable_store_error(exc) is not None:
            raise
        raise LedgerUnavailable(str(exc)) from exc


def _instant(value: str, what: str) -> str:
    instant = scheduled_instant(value)
    if instant is None:
        raise ValueError(f"{what} is not an instant with a timezone: {value!r}")
    return instant


def _now() -> str:
    return datetime.now(UTC).isoformat()


def open_for(conn: sqlite3.Connection, job_id: str) -> list[Occurrence]:
    """The open occurrences of *job_id*, earliest slot first. ``[]``: read, and nothing open."""
    with _store_errors():
        rows = conn.execute(f"SELECT {_COLUMNS} FROM occurrences WHERE job_id=? AND {_IS_OPEN}"
                            " ORDER BY due_at, created_at, id", (job_id,)).fetchall()
    return [Occurrence(*row) for row in rows]


def plan(conn: sqlite3.Connection, job_id: str, due_at: str, cause: Cause, *, schedule_key: str,
         not_before: Optional[str] = None, hold_reason: Optional[HoldReason] = None,
         retry_of: Optional[str] = None) -> Occurrence:
    """Add an occurrence: ``held`` with a *hold_reason*, else ``due``. With *retry_of* it is one attempt after that
    row. Raises ``sqlite3.IntegrityError``, with the transaction still usable, when the slot already has its
    ``schedule`` row."""
    now = _now()
    due_at = _instant(due_at, "due_at")
    if not_before is not None:
        not_before = _instant(not_before, "not_before")
    with _store_errors():
        attempt = 1
        if retry_of is not None:
            row = conn.execute("SELECT attempt FROM occurrences WHERE id=? AND job_id=?", (retry_of, job_id)).fetchone()
            if row is None:
                raise ValueError(f"retry_of {retry_of!r} is not an occurrence of job {job_id!r}")
            attempt = row[0] + 1
        occ = Occurrence(
            id=f"occ_{secrets.token_hex(8)}", job_id=job_id, due_at=due_at, cause=cause,
            state="held" if hold_reason else "due", not_before=not_before, hold_reason=hold_reason, owner=None,
            lease_until=None, attempt=attempt, retry_of=retry_of, execution_id=None, prompt=None,
            schedule_key=schedule_key, created_at=now, updated_at=now)
        values = tuple(getattr(occ, f.name) for f in fields(occ))
        conn.execute(f"INSERT INTO occurrences ({_COLUMNS}) VALUES ({','.join('?' * len(values))})", values)
    return occ


def claim_owner() -> str:
    """A new ``owner`` for one claim (module docstring)."""
    from cron.jobs import _machine_id  # cron.jobs will import this module

    return f"{_machine_id()}:{secrets.token_hex(16)}"


def claim(conn: sqlite3.Connection, occ_id: str, *, owner: str, lease_until: str) -> bool:
    """Take a ``due`` occurrence for *owner*, a new ``claim_owner()``. False: another owner has it, or it is not
    ``due``. The clock is not read: the caller's due scan decides when a row may start (``next_run_at``)."""
    lease_until = _instant(lease_until, "lease_until")
    with _store_errors():
        return conn.execute(
            "UPDATE occurrences SET state='claimed', owner=?, lease_until=?, updated_at=? WHERE id=? AND state='due'",
            (owner, lease_until, _now(), occ_id)).rowcount == 1


def move(conn: sqlite3.Connection, occ_id: str, *, expect: State, to: State, execution_id: Optional[str] = None,
         owner: Optional[str] = None) -> bool:
    """Compare-and-set the state. False: the state is no longer *expect*, or, with *owner*, the claim is no longer
    theirs (a worker that outlived its lease must not finish the run of the claim that replaced it).

    Owner and lease last while the row is claimed or running, the hold while it is held, the prompt while it is
    open."""
    if to == "claimed":
        raise ValueError("only claim() can claim an occurrence")
    cleared = []
    if to != "running":
        cleared += ["owner", "lease_until"]
    if expect == "held" and to != "held":
        cleared += ["not_before", "hold_reason"]
    if to in _CLOSED:
        cleared.append("prompt")
    with _store_errors():
        return conn.execute(
            f"UPDATE occurrences SET state=?, execution_id=coalesce(?, execution_id), updated_at=?"
            f"{''.join(f', {column}=NULL' for column in cleared)}"
            " WHERE id=? AND state=? AND (? IS NULL OR owner=?)",
            (to, execution_id, _now(), occ_id, expect, owner, owner)).rowcount == 1


def next_run_at(conn: sqlite3.Connection, job_id: str) -> Optional[str]:
    """The earliest time an open occurrence may start: its ``not_before``, else its ``due_at``. A claimed or running
    one is open too. None: read, and nothing open."""
    with _store_errors():
        return conn.execute(f"SELECT min(coalesce(not_before, due_at)) FROM occurrences WHERE job_id=? AND {_IS_OPEN}",
                            (job_id,)).fetchone()[0]


def prune(conn: sqlite3.Connection, *, keep_per_job: int = 50) -> int:
    """Delete closed occurrences past the newest *keep_per_job* of each job; returns how many. A job's newest ``done``
    slot always stays: it is the proof that a store rewound to an older time must not fire that slot again. The newest
    ``done`` row is kept for each cause, and apart for rows that descend from a manual run: those are not scheduled
    slots and must not take the place of one. The rows a kept row retries stay with it, else a later prune could not
    tell where it descends from."""
    newest = "ORDER BY due_at DESC, created_at DESC, id DESC"
    with _store_errors():
        return conn.execute(
            "DELETE FROM occurrences WHERE id NOT IN ("
            "WITH RECURSIVE line(id, cause, parent) AS (SELECT id, cause, retry_of FROM occurrences"
            " UNION SELECT line.id, o.cause, o.retry_of FROM line JOIN occurrences o ON o.id=line.parent),"
            " closed AS (SELECT id, retry_of, state,"
            f" row_number() OVER (PARTITION BY job_id {newest}) AS nth,"
            " row_number() OVER (PARTITION BY job_id, state, cause,"
            f" id IN (SELECT id FROM line WHERE cause='manual') {newest}) AS nth_alike"
            f" FROM occurrences WHERE NOT ({_IS_OPEN})),"
            f" kept(id, parent) AS (SELECT id, retry_of FROM occurrences WHERE {_IS_OPEN}"
            " UNION SELECT id, retry_of FROM closed WHERE nth <= ? OR (state='done' AND nth_alike=1)"
            " UNION SELECT o.id, o.retry_of FROM kept JOIN occurrences o ON o.id=kept.parent)"
            " SELECT id FROM kept)", (keep_per_job,)).rowcount


def record_comparison(conn: sqlite3.Connection, mismatches: int) -> None:
    """Count every committed comparison, not just the first warning per process."""
    conn.execute("CREATE TABLE IF NOT EXISTS occurrence_stats (id INTEGER PRIMARY KEY, "
                 "writes INTEGER NOT NULL, mismatches INTEGER NOT NULL, last_write TEXT NOT NULL)")
    conn.execute("INSERT INTO occurrence_stats VALUES(1, 1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                 "writes=writes+1, mismatches=mismatches+excluded.mismatches, last_write=excluded.last_write",
                 (mismatches, _now()))


def set_hold(conn: sqlite3.Connection, occ_id: str, reason: HoldReason, until: str) -> None:
    with _store_errors():
        conn.execute("UPDATE occurrences SET state='held', hold_reason=?, not_before=?, updated_at=? "
                     "WHERE id=? AND state IN ('due','held') AND (hold_reason IS NOT ? OR not_before IS NOT ?)",
                     (reason, until, _now(), occ_id, reason, until))


def active_row(job: dict, *, state: State, at: Optional[str] = None) -> Optional[Occurrence]:
    """C3 readers. A missing mirror (off, initial migration or interrupted second commit)
    leaves the committed marker in charge. Never authorize a replay from a stale row alone."""
    from cron import jobs, runtime_state
    from hermes_cli.record_switch import profile_mode

    directory = jobs._current_cron_store().cron_dir
    if not job.get("id") or profile_mode("cron_occurrences", directory.parent) != "on":
        return None
    with runtime_state.connect(directory, create=False) as conn:
        if conn is None:
            return None
        return next((r for r in open_for(conn, str(job["id"])) if r.state == state
                     and (at is None or r.due_at == scheduled_instant(at))), None)


def stamp_interruption(conn: sqlite3.Connection, jid: str, job: dict, key: str) -> None:
    """Use the original interruption time, never the boot time, for the age limit."""
    replay = job.get("replay_pending")
    marker = replay or job.get("restart_requeue")
    if not isinstance(marker, dict):
        return
    at = scheduled_instant(marker.get("marked_at" if replay else "at"))
    if not at:
        return
    cut = next((r for r in open_for(conn, jid) if r.state == "interrupted"), None)
    if cut is None:
        # The watchdog may have spooled this request before shadow was enabled.
        cut = plan(conn, jid, at, "manual", schedule_key=key)
        move(conn, cut.id, expect="due", to="interrupted")
    conn.execute("UPDATE occurrences SET execution_id=coalesce(?, execution_id), updated_at=? WHERE id=?",
                 (marker.get("run_id"), at, cut.id))
