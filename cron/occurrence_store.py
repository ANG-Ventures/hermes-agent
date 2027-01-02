"""One row per run a cron job owes: the ``occurrences`` table of ``cron/runtime_state.db``
(docs/ontology/a1-providers-messages-cron.md, section 9; the table is in ``runtime_state._SCHEMA``).

Writers take the open occurrence transaction under the jobs lock. The slot mirror follows the
committed job fields; active_row reads the rows that decide for the on-mode planners. Nothing here commits.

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
from typing import Any, Iterator, Literal, Optional, get_args

from cron.constants import FIRE_CLAIM_SKEW_SECONDS
from cron.occurrences import LedgerUnavailable, scheduled_instant

Cause = Literal["schedule", "manual", "catch_up", "retry", "requeue", "replay"]
State = Literal["due", "claimed", "running", "held", "interrupted", "done", "missed", "cancelled"]
HoldReason = Literal["quota", "unreachable", "spread", "dispatch"]

_CLOSED = ("done", "missed", "cancelled")
_IS_OPEN = "state IN ('due','claimed','running','held','interrupted')"  # as idx_occ_open spells it
# A run that ended well before the slot it is booked on proves nothing about that slot, as in
# ``occurrences.proves_slot``. Not unixepoch(): that needs SQLite 3.38.
_PROVES_SLOT = ("CAST(strftime('%s', updated_at) AS INTEGER) >= "
                f"CAST(strftime('%s', due_at) AS INTEGER) - {FIRE_CLAIM_SKEW_SECONDS}")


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


def open_for(conn: sqlite3.Connection, job_id: Optional[str]) -> list[Occurrence]:
    """The open occurrences of *job_id* (None: of every job), earliest slot first. ``[]``: read, and nothing open."""
    with _store_errors():
        rows = conn.execute(f"SELECT {_COLUMNS} FROM occurrences WHERE {'job_id=? AND ' if job_id is not None else ''}"
                            f"{_IS_OPEN} ORDER BY due_at, created_at, id",
                            () if job_id is None else (job_id,)).fetchall()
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


def closed_count(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT count(*) FROM occurrences WHERE NOT ({_IS_OPEN})").fetchone()[0]


def holds_slots(conn: sqlite3.Connection) -> bool:
    """``hand_back`` has something to do."""
    return conn.execute(f"SELECT 1 FROM occurrences WHERE {_IS_OPEN} UNION ALL"
                        " SELECT 1 FROM mirror_state WHERE k GLOB 'occ:*' LIMIT 1").fetchone() is not None


def hand_back(conn: sqlite3.Connection) -> None:
    """jobs.json holds the slots from here on: only the closed rows stay. A scan makes the open ones again."""
    conn.execute(f"DELETE FROM occurrences WHERE {_IS_OPEN}")
    conn.execute("DELETE FROM mirror_state WHERE k GLOB 'occ:*'")


# --- the portable copy: what a staged jobs.json carries for a store that leaves its database behind ---
#
# Every row of the jobs in the file, closed ones too: a job's newest ``done`` row is its completion watermark, and a
# retry names the row it repeats. ``deciding``: the jobs whose rows decide (their ``occ:`` marker). With both put back,
# the next scan answers as the source's would, under any value of the switch.

SNAPSHOT_KEY = "cron_occurrences"  # top level of jobs.json
SNAPSHOT_VERSION = 1  # a change of the columns, or of what they mean, needs a new one
_TEXT_OR_NULL = ("not_before", "hold_reason", "owner", "lease_until", "retry_of", "execution_id", "prompt")
_INSTANTS = ("due_at", "not_before", "lease_until", "created_at", "updated_at")


class SnapshotRefused(ValueError):
    """The occurrences cannot be carried over without a guess."""


def _job_counts(jobs: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in jobs:
        if isinstance(job, dict) and job.get("id"):
            counts[str(job["id"])] = counts.get(str(job["id"]), 0) + 1
    return counts


def snapshot(conn: sqlite3.Connection, jobs: list[Any]) -> Optional[dict[str, Any]]:
    """The portable copy of the occurrences of *jobs*; None when the store has none. Raises ``SnapshotRefused``."""
    known = _job_counts(jobs)
    deciding = {k.removeprefix("occ:") for (k,) in conn.execute("SELECT k FROM mirror_state WHERE k GLOB 'occ:*'")}
    found = conn.execute(f"SELECT {_COLUMNS} FROM occurrences ORDER BY job_id, due_at, created_at, id").fetchall()
    rows = [list(row) for row in found if row[1] in known]
    # The history of a job that is gone stays behind, as its run state does. A slot it still owes does not.
    if lost := sorted({str(row[1]) for row in found if row[1] not in known and row[1] in deciding
                       and row[4] not in _CLOSED}):
        raise SnapshotRefused(f"open occurrences of job(s) {', '.join(lost)}, which jobs.json does not define")
    if not rows and not deciding & known.keys():
        return None
    out = {"version": SNAPSHOT_VERSION, "count": len(rows), "deciding": sorted(deciding & known.keys()),
           "columns": [f.name for f in fields(Occurrence)], "rows": rows}
    read_snapshot(out, jobs)
    return out


def read_snapshot(value: Any, jobs: list[Any]) -> tuple[list[Occurrence], list[str]]:
    """``(rows, deciding)`` of a portable copy that belongs to *jobs*, checked in full before anything is written.
    Raises ``SnapshotRefused``."""
    version = value.get("version") if isinstance(value, dict) else None
    if type(version) is int and version > SNAPSHOT_VERSION:
        raise SnapshotRefused(f"its cron occurrences have version {version} and this Hermes reads {SNAPSHOT_VERSION}; "
                              "update Hermes here first")
    if (type(version) is not int or version != SNAPSHOT_VERSION
            or value.keys() != {"version", "count", "deciding", "columns", "rows"}
            or value["columns"] != [f.name for f in fields(Occurrence)]
            or not isinstance(value["rows"], list) or type(value["count"]) is not int
            or value["count"] != len(value["rows"])):
        raise SnapshotRefused("its cron occurrences are incomplete or not in a known form")
    known, deciding = _job_counts(jobs), value["deciding"]
    if (not isinstance(deciding, list) or not all(isinstance(jid, str) and jid in known for jid in deciding)
            or len(set(deciding)) != len(deciding)):
        raise SnapshotRefused("its cron occurrences decide for a job that jobs.json does not define")
    rows = []
    for raw in value["rows"]:
        if not isinstance(raw, list) or len(raw) != len(value["columns"]):
            raise SnapshotRefused("a cron occurrence is cut short")
        row = Occurrence(*raw)
        if wrong := _row_fault(row, known):
            raise SnapshotRefused(f"cron occurrence {row.id!r} of job {row.job_id!r} {wrong}")
        rows.append(row)
    _refuse_conflicts(rows)
    return rows, deciding


def _row_fault(row: Occurrence, known: dict[str, int]) -> Optional[str]:
    """What is wrong with one row by itself, as the writers of this module would never leave it."""
    for f in fields(row):
        cell = getattr(row, f.name)
        if f.name == "attempt":
            if type(cell) is not int:
                return "has no attempt number"
        elif not (isinstance(cell, str) and cell) and not (f.name in _TEXT_OR_NULL and (cell is None or cell == "")):
            return f"has no valid {f.name}"
        elif f.name in _INSTANTS and cell is not None and scheduled_instant(cell) != cell:
            return f"has a damaged {f.name}"
    if row.job_id not in known:
        return "belongs to no job in jobs.json"
    if known[row.job_id] > 1:
        return f"could belong to any of {known[row.job_id]} jobs with that id"
    if row.cause not in get_args(Cause) or row.state not in get_args(State):
        return "has an unknown cause or state"
    if (row.state == "held") != (row.hold_reason in get_args(HoldReason)) or (
            row.state != "held" and (row.hold_reason is not None or row.not_before is not None)):
        return "has a hold that does not fit its state"
    if (row.state in ("claimed", "running")) != (row.owner is not None) or (row.owner is None and row.lease_until):
        return "has an owner that does not fit its state"
    if row.state in _CLOSED and row.prompt is not None:
        return "is over and still has a prompt"
    return None


def _refuse_conflicts(rows: list[Occurrence]) -> None:
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(rows):
        raise SnapshotRefused("two cron occurrences have one id")
    slots: set[tuple[str, str, str]] = set()
    for row in rows:
        before = by_id.get(row.retry_of) if row.retry_of is not None else None
        if row.retry_of is not None and (before is None or before.job_id != row.job_id):
            raise SnapshotRefused(f"cron occurrence {row.id!r} of job {row.job_id!r} repeats a run that is missing")
        if row.attempt != (before.attempt + 1 if before else 1):  # also what keeps the line free of a ring
            raise SnapshotRefused(f"cron occurrence {row.id!r} of job {row.job_id!r} has a wrong attempt number")
        for kind in (["the slot"] if row.cause == "schedule" else []) + (["a wait"] if row.state in ("due", "held") else []):
            if (slot := (row.job_id, row.due_at, kind)) in slots:
                raise SnapshotRefused(f"job {row.job_id!r} has {kind} at {row.due_at} twice")
            slots.add(slot)


def put_snapshot(conn: sqlite3.Connection, rows: list[Occurrence], deciding: list[str]) -> None:
    """Write what ``read_snapshot`` returned into a new database (caller owns the transaction)."""
    conn.executemany(f"INSERT INTO occurrences ({_COLUMNS}) VALUES ({','.join('?' * len(fields(Occurrence)))})",
                     [tuple(getattr(row, f.name) for f in fields(row)) for row in rows])
    conn.executemany("INSERT INTO mirror_state(k, v) VALUES (?, 1)", [(f"occ:{jid}",) for jid in deciding])


def record_comparison(conn: sqlite3.Connection, mismatches: int) -> None:
    """Count every committed comparison, not just the first warning per process."""
    conn.execute("INSERT INTO occurrence_stats VALUES(1, 1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                 "writes=writes+1, mismatches=mismatches+excluded.mismatches, last_write=excluded.last_write",
                 (mismatches, _now()))


def set_hold(conn: sqlite3.Connection, occ_id: str, reason: HoldReason, until: str) -> None:
    with _store_errors():
        conn.execute("UPDATE occurrences SET state='held', hold_reason=?, not_before=?, updated_at=? "
                     "WHERE id=? AND state IN ('due','held') AND (hold_reason IS NOT ? OR not_before IS NOT ?)",
                     (reason, until, _now(), occ_id, reason, until))


def end_quota_hold(conn: sqlite3.Connection, occ_id: str) -> None:
    """The provider answered before the deadline of this row."""
    with _store_errors():
        conn.execute("UPDATE occurrences SET state='due', hold_reason=NULL, not_before=NULL, updated_at=? "
                     "WHERE id=? AND state='held' AND hold_reason='quota'", (_now(), occ_id))


def active_row(job: dict, *, state: State, at: Optional[str] = None) -> Optional[Occurrence]:
    """C3 readers. None leaves the committed fields in charge: the switch is not on, the rows of this job do not
    decide (no ``occ:`` marker: a write the mirror skipped may be behind them), or the store cannot be read."""
    from cron import jobs

    rows = jobs.deciding_rows(str(job["id"])) if job.get("id") else []
    slot = scheduled_instant(at)
    return next((r for r in rows if r.state == state and (at is None or r.due_at == slot)), None)


def stamp_interruption(conn: sqlite3.Connection, jid: str, job: dict, key: str) -> None:
    """Use the original interruption time, never the boot time, for the age limit."""
    replay = job.get("replay_pending")
    marker = replay or job.get("restart_requeue")
    if not isinstance(marker, dict):
        return
    at = scheduled_instant(marker.get("marked_at" if replay else "at"))
    if not at:
        return
    run_id = marker.get("run_id")
    cuts = sorted((r for r in open_for(conn, jid) if r.state == "interrupted"),
                  key=lambda r: (run_id is not None and r.execution_id == run_id, r.updated_at, r.created_at))
    for older in cuts[:-1]:  # one re-fire is owed, for the newest interruption
        move(conn, older.id, expect="interrupted", to="done")
    cut = cuts[-1] if cuts else None
    if cut is None:
        # The watchdog may have spooled this request before shadow was enabled.
        cut = plan(conn, jid, at, "manual", schedule_key=key)
        move(conn, cut.id, expect="due", to="interrupted")
    conn.execute("UPDATE occurrences SET execution_id=coalesce(?, execution_id), updated_at=? WHERE id=?",
                 (run_id, at, cut.id))


class ClaimLost(Exception):
    """The conditional update lost; roll back the job fields with it."""


def retryable_attempt(jid, instant):
    # A finished attempt is not necessarily a successful execution.
    from cron.executions import _transaction
    with _transaction() as ledger:
        return ledger.execute(
            "SELECT 1 FROM executions WHERE job_id=? AND scheduled_instant=? "
            "AND status IN ('failed','unknown','cancelled') LIMIT 1", (jid, instant)).fetchone() is not None


def newest_done(conn: sqlite3.Connection, jid: Optional[str]) -> dict[str, str]:
    """The newest scheduled slot that is over, by job: of *jid*, or of every job (None)."""
    # An extra manual run (including its retries) never consumes a scheduled slot. A slot run again does: that run's
    # row is a retry on the instant of the slot's own row.
    with _store_errors():
        return dict(conn.execute("SELECT job_id, max(due_at) FROM occurrences WHERE state='done' "
                                 "AND (cause IN ('schedule','catch_up') OR cause='retry' AND EXISTS (SELECT 1 FROM "
                                 "occurrences own WHERE own.job_id=occurrences.job_id AND own.due_at=occurrences.due_at "
                                 "AND own.cause='schedule')) AND (? IS NULL OR job_id=?) "
                                 f"AND {_PROVES_SLOT} GROUP BY job_id", (jid, jid)).fetchall())


def slot_kept(conn: sqlite3.Connection, jid: str, at: str) -> bool:
    """Some row, open or over, stands for the slot *at*. False: none was made, all were lost, or every run booked on
    it ended before it. Only the slot's own row says that it was given up: a cancelled repeat of it says nothing."""
    with _store_errors():
        return conn.execute(f"SELECT 1 FROM occurrences WHERE job_id=? AND due_at=? AND ({_IS_OPEN} OR state='done' AND "
                            f"{_PROVES_SLOT} OR state IN ('missed','cancelled') AND cause='schedule')",
                            (jid, at)).fetchone() is not None


@dataclass(frozen=True)
class Decision:
    latest: Optional[str]
    blocked: bool


def _blocked(job, rows, latest):
    from cron.jobs import _claim_owner_is_dead, _hermes_now, _occ_instant
    now = _hermes_now().astimezone(UTC).isoformat()
    for row in rows:
        if row.state in ('claimed', 'running') and row.owner != (job.get('fire_claim') or {}).get('by'):
            if row.lease_until and row.lease_until > now and not _claim_owner_is_dead({'by': row.owner}):
                return True
    waiting = [r for r in rows if r.state in ('due', 'held')]
    if waiting:
        return all(r.state == 'held' and (r.not_before or r.due_at) > now for r in waiting)
    at = _occ_instant(job.get('next_run_at'))
    # A closed slot is not a provider run-now. Let the scan settle a proven completion,
    # repair an absent schedule, or consume an interruption marker.
    return bool(at and (not latest or latest < at) and not rows)


def unclaimed_dispatch(job, rows, now):
    """Only a still-waiting row can come back. The stamp supplies dispatcher liveness
    and wall-zone spelling, not authority to recreate a closed occurrence."""
    from cron.occurrences import unclaimed_pending_slot

    if not job.get('pending_slot'):
        return None
    slot = unclaimed_pending_slot(job, now)
    at = scheduled_instant(slot)
    if at and any(r.due_at == at and (r.state == 'due' or r.state == 'held' and
                  (r.not_before or r.due_at) <= now.astimezone(UTC).isoformat()) for r in rows):
        return slot
    return None


def _project(job, rows):
    """Project the waiting slots, preserving the wall-zone spelling of an equal instant.
    A tick's pending slot precedes the already advanced next slot. Keep the pending
    owner's stamp so unclaimed_pending_slot can still check liveness.
    """
    from cron import extra_fire
    waiting = [r for r in rows if r.state in ('due', 'held')]
    pending = job.get('pending_slot') or {}
    if not isinstance(pending, dict):
        pending = {}
    stamp = scheduled_instant(pending.get('scheduled_at'))
    if stamp and not any(r.due_at == stamp for r in waiting):
        job.pop('pending_slot', None)
    elif stamp and len(waiting) > 1:
        waiting = [r for r in waiting if r.due_at != stamp]
    if not waiting:
        return
    # A run-now asked for over a waiting re-fire has two such rows. The fields, written with them, name the one in front.
    asked, front = [r for r in waiting if r.cause in ('manual', 'requeue', 'replay')], scheduled_instant(job.get('next_run_at'))
    row = next((r for r in asked if r.due_at == front), (asked or waiting)[0])
    # Dispatch and spread delay eligibility, never the nominal cron instant.
    at = row.not_before if row.hold_reason == 'quota' and row.not_before else row.due_at
    if scheduled_instant(job.get('next_run_at')) != at:
        job['next_run_at'] = at
    if row.cause in ('manual', 'requeue', 'replay'):
        job['manual_run_at'] = job['next_run_at']
        if row.prompt is not None:
            job['manual_run_prompt'] = row.prompt
        if other := next((r for r in waiting if r.id != row.id), None):
            job[extra_fire.RESTORE_KEY] = other.due_at
    elif row.cause == 'schedule' and (job.get('schedule') or {}).get('kind') == 'cron':
        from cron.jobs import NEXT_RUN_EXPR_KEY
        job[NEXT_RUN_EXPR_KEY] = row.schedule_key
    if row.hold_reason == 'quota':
        if row.cause == 'retry':
            job['quota_hold_cron_expr'] = row.schedule_key
        job['quota_hold_until'] = job['next_run_at']  # this instant, and spelled alike: readers compare the text


def _last_run_key(conn, jid):
    """The schedule the last run of *jid* came from. None: no row of it, or a run by hand, which has no slot."""
    row = conn.execute("SELECT schedule_key, cause FROM occurrences WHERE job_id=? AND state='done' "
                       "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (jid,)).fetchone()
    return row[0] if row and row[1] != 'manual' else None


def _adopt(conn, job, jid):
    """The fields decided until now: bring the rows of *job* in step with them. Returns where open rows were not
    (a write the mirror skipped), as ``jobs._occurrence_mismatches`` does."""
    from cron.jobs import _follow_slots, _occurrence_mismatches, _slots_of
    from cron.quota_hold import park_edited_slot
    slots = _slots_of(job)
    rows = open_for(conn, jid)
    behind = _occurrence_mismatches(conn, jid, slots, job) if rows else []
    # A failed shadow release can leave a hold on the right instant.
    for row in rows:
        if row.state in ('due', 'held') and row.due_at == slots.next_at:
            if row.cause != slots.cause and row.cause not in ('requeue', 'replay'):
                move(conn, row.id, expect=row.state, to='cancelled')
                continue
        if row.state == 'held' and row.hold_reason != 'quota' and not job.get('unreachable_retry'):
            move(conn, row.id, expect='held', to='due')
    _follow_slots(conn, jid, _slots_of(job) if park_edited_slot(job, _last_run_key(conn, jid)) else slots, {}, job)
    return behind


def _lost(conn, jid, value, latest):
    """The job waits for the slot *value*, which has no row, open or over: it was lost, not used up."""
    at = scheduled_instant(value)
    return bool(at and (not latest or latest < at) and not slot_kept(conn, jid, at))


def _dispatched(job):
    """The slot a tick handed out and nobody has claimed."""
    pending = job.get('pending_slot')
    return pending.get('scheduled_at') if isinstance(pending, dict) else None


def _advance_closed(conn, job, jid, latest, enabled):
    from cron.jobs import _stamp_next_run_expr, _hermes_now, compute_next_run, _follow_slots, _slots_of

    slots = _slots_of(job)
    at = slots.next_at
    if not at or slots.cause != 'schedule' or slots.owner:
        return
    schedule, state = job.get('schedule') or {}, None
    if not enabled and latest and latest >= at:
        if schedule.get('kind') == 'once':
            # enabled/state are definitions, not SQLite runtime fields. Persist
            # the consumed slot first, even if the definition save is interrupted.
            job['next_run_at'] = None
            job['last_run_at'] = job.get('last_run_at') or latest
            _follow_slots(conn, jid, _slots_of(job), {}, job)
            return
        after = latest
    elif schedule.get('kind') in ('interval', 'cron') and (state := conn.execute(
            "SELECT state FROM occurrences WHERE job_id=? AND due_at=? AND cause='schedule' "
            "AND state IN ('missed','cancelled')", (jid, at)).fetchone()):
        after = at
    else:
        return
    if nxt := compute_next_run(schedule, after, timezone=job.get('timezone')):
        if enabled and state == ('cancelled',) and datetime.fromisoformat(nxt) > _hermes_now():
            return  # nothing runs in place of a cancelled slot; the job goes on with the slot after it
        job['next_run_at'] = nxt
        _stamp_next_run_expr(job)
        _follow_slots(conn, jid, _slots_of(job), {}, job)


@dataclass(frozen=True)
class Reconciled:
    changed: dict[str, dict]  # the runtime row of each job whose fields the rows corrected
    decisions: dict[str, Decision]
    rows: dict[str, list[Occurrence]]  # open, of each job the rows decide for
    behind: list[tuple]  # (job, field, by the fields, by the rows) of rows found out of step at their adoption
    lost: list[str]  # jobs that waited for a slot without a row


def reconcile(conn, local, *, enabled, named=None):
    """Per-job authority survives process restarts and partial (runs_on) scans.
    Publish the direction together with all repairs, never before them.
    """
    from cron import extra_fire
    from cron import runtime_state as rs
    out = Reconciled({}, {}, {}, [], [])
    changed, done = out.changed, out.decisions
    one = str(local[0]['id']) if len(local) == 1 else None  # a scan reads each table once, not once per job
    markers = {k for (k,) in conn.execute("SELECT k FROM mirror_state WHERE k GLOB 'occ:*' AND (? IS NULL OR k=?)",
                                          (one, f'occ:{one}'))}
    waiting, newest = {}, newest_done(conn, one)
    for row in open_for(conn, one):
        waiting.setdefault(row.job_id, []).append(row)
    adopted = 0
    for job in local:
        jid = str(job['id'])
        marker = 'occ:' + jid
        rows, latest = waiting.get(jid, []), newest.get(jid)
        if marker not in markers:
            if not enabled:
                continue
            adopted += bool(rows)
            out.behind.extend((jid, *found) for found in _adopt(conn, job, jid))
            conn.execute('INSERT INTO mirror_state(k,v) VALUES (?,1)', (marker,))
            rows = open_for(conn, jid)
        elif enabled and (_lost(conn, jid, _dispatched(job), latest)
                          # a queued run-now has a second row, of the slot under it
                          or (not rows or extra_fire.queued(job)) and _lost(conn, jid, job.get('next_run_at'), latest)):
            _adopt(conn, job, jid)
            out.lost.append(jid)
            rows = open_for(conn, jid)
        copy = dict(job)
        _project(copy, rows)
        if not rows or not enabled:
            _advance_closed(conn, copy, jid, latest, enabled)
            rows = open_for(conn, jid)
        if enabled:
            # The schedule fingerprint belongs to the occurrence. Fold it back
            # only when handing authority to the field reader.
            copy.pop('next_run_expr', None)
            copy.pop('quota_hold_cron_expr', None)
        if copy != job:
            changed[jid] = rs.split_job(copy)[1]
        if enabled:
            stale = named and conn.execute(
                "SELECT 1 FROM occurrences WHERE job_id=? AND due_at=? AND cause='schedule' "
                "AND state IN ('cancelled','missed')", (jid, named)).fetchone()
            done[jid] = Decision(latest, bool(stale) or _blocked(copy, rows, latest))
            out.rows[jid] = rows
        else:
            conn.execute('DELETE FROM mirror_state WHERE k=?', (marker,))
    if changed:
        rs.upsert_rows(conn, changed)
    if adopted:
        record_comparison(conn, len(out.behind))
    return out
