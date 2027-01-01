"""Claims left behind by a dispatcher that is gone (t_d5adfc2f).

A tick claims a card and books its host before it starts the worker. A dispatcher killed in between left the card
``running`` with no worker pid, and nothing on the board told a start that never began from one whose process
exists. So every such claim waited the claim TTL (900 s) and was charged one failure, its reservation row held the
host for 30 minutes, and a worker whose pid had not been written yet was started a second time at the TTL.

The tick now writes what it holds into the ``claimed`` event (:func:`mark`): its own pid and start fingerprint, and
the reservation it booked. :func:`recover` runs at the start of every tick. For a marked claim whose dispatcher is
gone (its pid is dead, or belongs to another process or another boot) it looks for the run's worker among this
host's processes: a worker's environment names its card and run. A worker that exists gets its pid on the card and
keeps the claim. With no worker the claim is released at once and its reservation with it; the card is charged a
failure only when a start had been recorded, so a worker existed and has died.

What proves "no worker", per claim (:meth:`_Table.may_hide`):

- A start that never began has none: the tick stamps the run's host (``record_placement``) before it starts
  anything for the claim.
- A process that started before the claim was written is not its worker, readable or not. The claim's time is its
  event's whole second and a process's is the kernel's start time; ``_GRAIN_S`` is allowed between the two.
- A process started later proves "not this worker" only by an environment that reads and is not empty. One that
  cannot be read, or reads empty (on macOS every ``ssh [mux]`` master does), may be the worker whatever its
  command line says: the claim is held, the other claims are judged on their own.
- Two things such a process cannot hide. A pid the board holds as another running card's worker, and that still
  is that process, is that card's worker. And a worker is its dispatcher's own child (``_default_spawn``), so once
  the dispatcher is gone its parent is pid 1 or one of the dispatcher's ancestors, which the claim lists: a
  process with any other parent (an ``sshd-session``, a browser's helper) was never that dispatcher's child.
- A held claim waits for the TTL sweep, which charges it by the same rule (:func:`never_started`): no failure
  for a card whose start the dead tick had not recorded.

Anything else unsure leaves the claim to the TTL sweep (``release_stale_claims``), as before: an unmarked claim (a
claim by hand, ``spawn_now``, a tick given a caller's ``spawn_fn``, a board written by older code), a dispatcher
still running, a run with a ``spawned`` or ``heartbeat`` event.

Not covered: a reservation booked for a card the dead tick had not claimed yet (one row at most per kill) keeps
its TTL, and so does the row of a worker found here whose ``worker_allocated`` event was never written. A clock
stepped back by more than ``_GRAIN_S`` between a claim and its worker's start makes that worker look older than
its claim. A child that still shows the dispatcher's environment (between its fork and its exec) reads as "not a
worker". The identity probe carries the worker's environment and is adopted in its place; the crash sweep then
books the run. A worker's local process that died while its loop on a pool host lives is not seen here: the
run's ``loop_host_sent`` record holds the next run back, as on main.
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

import psutil

from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_dispatch as _kbd
from hermes_cli import kanban_headroom as _kh
from hermes_cli import kanban_records as _krec
from hermes_cli.process_identity import process_birth

MARK = "dispatcher"
BASIS = "dispatcher_gone"
# A run with one of these has (or had) a worker the board knows: the TTL sweep and the crash sweep judge it.
_WORKER_EVENTS = ("spawned", "heartbeat", "worker_registered")
# Between a claim's time and a process's start time read later: the 2 s the start fingerprints allow for a clock
# step or the boot-time grain (``gateway.status.START_TIME_DRIFT_TOLERANCE``).
_GRAIN_S = 2.0


@functools.lru_cache(maxsize=4)
def _own(pid: int) -> dict:
    """Read once: an ancestor that dies hands this process to one of its own ancestors, already in the list."""
    try:
        ancestors = {"ancestors": [p.pid for p in psutil.Process(pid).parents()]}
    except psutil.Error:
        ancestors = {}      # no list: every unreadable process stays a possible worker
    return {"pid": pid, "fingerprint": _kbd._process_fingerprint(pid), **ancestors}


def mark(spawn_fn: Any, plan: Any = None, reservation: Optional[str] = None) -> Optional[dict]:
    """What a tick's claim adds to its ``claimed`` event: who claimed, and the reservation the claim holds on
    ``plan``. None for a caller's own ``spawn_fn``: only the dispatcher's own start is known to put the card
    and run in the worker's environment, which is how :func:`recover` proves a worker exists or does not."""
    if spawn_fn is not None:
        return None
    via = plan.reservation_via(reservation) if plan is not None and reservation else None
    return {MARK: {**_own(os.getpid()),
                   **({_kh.RESERVATION_KEY: reservation} if plan is not None and reservation else {}),
                   **({_kh.RESERVATION_VIA_KEY: via} if via else {})}}


@dataclass(frozen=True)
class _Claim:
    task: str
    run: int
    lock: str
    row: Any
    mark: dict
    at: float           # when the claim was written (its event's whole second)
    begun: bool         # the tick had begun this claim's start: only then can a worker exist


def _gone(m: dict) -> bool:
    """The dispatcher that wrote ``m`` no longer runs: no such pid, or the pid is another process (or boot) now."""
    pid = m.get("pid")
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    fingerprint = m.get("fingerprint")
    if isinstance(fingerprint, str) and fingerprint:
        return not _kbd._worker_alive(pid, fingerprint)
    return not _kb._pid_alive(pid)


def _left(conn: sqlite3.Connection) -> list[_Claim]:
    """Marked claims of this host with no worker pid and no worker event, whose dispatcher is gone."""
    host = _kb._host_prefix()
    out = []
    for row in _kbd._pidless_claims(conn):
        if not str(row["claim_lock"]).startswith(host):
            continue
        try:
            m = json.loads(row["claimed"] or "{}").get(MARK)
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(m, dict) or row["claim_lock"] != f"{host}{m.get('pid')}" or not _gone(m):
            continue
        if _has_event(conn, row["id"], row["current_run_id"], _WORKER_EVENTS):
            continue
        out.append(_Claim(row["id"], int(row["current_run_id"]), row["claim_lock"], row, m,
                          at=float(row["claimed_at"]), begun=row["start_host"] is not None))
    return out


def _has_event(conn: sqlite3.Connection, task: str, run: int, kinds: tuple) -> bool:
    return any(_kb._latest_event(conn, task, kind, run) is not None for kind in kinds)


def _born(proc: psutil.Process) -> Optional[float]:
    try:
        return process_birth(proc)
    except Exception:  # health: allow BLE001 -- psutil on macOS raises SystemError too; None = it may be younger than any claim
        return None


@dataclass(frozen=True)
class _Table:
    """One pass over this host's processes, read for ``claims``."""

    named: dict[tuple[str, str], list[tuple[float, int]]]   # (start time, pid) per (card, run) its environment names
    unread: list[tuple[Optional[float], int, Optional[int]]]    # (start time, pid, parent) of ours whose environment
    #                                                             is unreadable or empty: maybe a worker

    @classmethod
    def read(cls, conn: sqlite3.Connection, claims: list[_Claim]) -> "_Table":
        named: dict[tuple[str, str], list[tuple[float, int]]] = {(c.task, str(c.run)): [] for c in claims}
        unread: list[tuple[Optional[float], int, Optional[int]]] = []
        geteuid = getattr(os, "geteuid", None)
        euid = geteuid() if geteuid is not None else None
        me = os.getpid()
        for proc in psutil.process_iter(["pid", "ppid", "status", "uids"]):
            info = proc.info
            pid = int(info["pid"])
            if pid == me or pid <= 1 or info.get("status") == psutil.STATUS_ZOMBIE:
                continue
            try:
                env = proc.environ()
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except Exception:  # health: allow BLE001 -- psutil on macOS raises SystemError too; unread = maybe a worker
                env = None
            if env:
                key = (env.get("HERMES_KANBAN_TASK"), env.get("HERMES_KANBAN_RUN_ID"))
                if key in named:
                    born = _born(proc)
                    named[key].append((float("inf") if born is None else born, pid))
                continue
            uids = info.get("uids")
            if euid is not None and uids is not None and getattr(uids, "effective", euid) != euid:
                continue        # workers are started as this user
            unread.append((_born(proc), pid, info.get("ppid")))
        if unread:
            # The board's own record of a pid outranks an environment that cannot be read.
            host = _kb._host_prefix()
            recorded = {int(r["worker_pid"]): r["worker_started_at"] for r in _kbd._recorded_workers(conn)
                        if str(r["claim_lock"] or "").startswith(host)}
            unread = [u for u in unread if u[1] not in recorded or _kbd._pid_recycled(u[1], recorded[u[1]])]
        return cls(named, unread)

    def may_hide(self, claim: _Claim) -> bool:
        """A process that could be ``claim``'s worker exists and cannot be told from it."""
        if not claim.begun:
            return False
        near = claim.mark.get("ancestors")
        return any((born is None or born >= claim.at - _GRAIN_S)
                   and (not isinstance(near, list) or parent is None or parent <= 1 or parent in near)
                   for born, _pid, parent in self.unread)


def never_started(conn: sqlite3.Connection, task: str, run: Optional[int], lock: Optional[str]) -> bool:
    """For the TTL sweep, of the claim it releases: a tick made it and its dispatcher is gone with no start of a
    worker recorded. That is the dispatcher's end, not a failed attempt of the card: it is not charged."""
    if run is None or not lock:
        return False
    claimed = _kb._latest_event(conn, task, "claimed", run)
    try:
        m = json.loads(claimed["payload"] or "{}").get(MARK) if claimed is not None else None
    except (TypeError, ValueError, AttributeError):
        return False
    return (isinstance(m, dict) and lock == f"{_kb._host_prefix()}{m.get('pid')}" and _gone(m)
            and not _has_event(conn, task, int(run), _WORKER_EVENTS + _kh._PLACED_READ_KINDS))


def _release(conn: sqlite3.Connection, claim: _Claim, failure_limit: Optional[int]) -> bool:
    """Hand the card back: no worker of this run exists and nothing can start one any more."""
    pid = claim.mark.get("pid")
    started = _has_event(conn, claim.task, claim.run, _kh._PLACED_READ_KINDS)
    error = f"stale_lock={claim.lock} [dispatcher {pid} is gone; " + (
        "its worker is gone too]" if started else "it had started no worker]")
    with _kb.write_txn(conn):
        if _has_event(conn, claim.task, claim.run, _WORKER_EVENTS):
            return False        # a worker spoke since the read: not ours to release
        retry = _kb._retry_status_for_run(conn, claim.task, claim.run)
        policy = _kb._kdb.work_policy(claim.row)
        if not _kbd._release_pidless_claim(conn, claim.task, claim.lock, claim.run, policy.requeue_status(retry)):
            return False
        named = _kh.run_reservation(conn, claim.task, claim.run)[0]    # the run's close releases this one itself
        run_id = _kb._record_reclaim(
            conn, claim.task, {"host_local": True, "claimer_pid_dead": pid, "terminated": True,
                               "dead_claimer_release_basis": BASIS, "worker_started": started},
            error=error, payload={"stale_lock": claim.lock, "worker_pid": None, "retry_status": retry})
        if not policy.retry:
            _kb._kdb.park_event(conn, claim.task, outcome="reclaimed", retry_status=retry, run_id=run_id)
    rid = claim.mark.get(_kh.RESERVATION_KEY)
    if named is None and isinstance(rid, str) and rid:
        # Booked by the dead tick and written nowhere but in its claim: without this the row holds the host
        # for its whole TTL (30 minutes) and can keep this very card from starting again.
        if claim.mark.get(_kh.RESERVATION_VIA_KEY) == _kh.VIA_ALLOC_CLIENT:
            _kh.release_alloc(rid)
        else:
            _kh.release_reservation(rid)
    if started:
        _kbd._count_failure(conn, claim.task, error, outcome="reclaimed", failure_limit=failure_limit,
                             release_claim=False, end_run=False, closed_run_id=run_id,
                             event_payload_extra={"worker_pid": None, "retry_status": retry})
    return True


def _released(conn: sqlite3.Connection, claim: _Claim, failure_limit: Optional[int]) -> bool:
    with _krec.one_card(conn, claim.task, "gone dispatcher"):
        return _release(conn, claim, failure_limit)
    return False    # refused: the TTL sweep settles the claim


def recover(conn: sqlite3.Connection, *, failure_limit: Optional[int] = None) -> int:
    """Settle the claims a gone dispatcher left on this board; the number released. Never raises into the tick:
    what it cannot settle waits for the TTL sweep."""
    try:
        claims = _left(conn)
        if not claims:
            return 0
        table = _Table.read(conn, claims)
        released, held = 0, 0
        for claim in claims:
            pids = table.named[(claim.task, str(claim.run))]
            if pids:
                pid = min(pids)[1]      # the oldest: a worker's children carry its environment
                kept = _kbd.adopt_worker_pid(conn, claim.task, claim.run, pid, claim_lock=claim.lock)
                _kb._log.warning("kanban dispatch: %s run %s was started by dispatcher %s, which is gone before it "
                                 "wrote the worker's pid; worker %s %s", claim.task, claim.run,
                                 claim.mark.get("pid"), pid, "keeps the claim" if kept else "no longer holds it")
            elif table.may_hide(claim):
                held += 1
            elif _released(conn, claim, failure_limit):
                released += 1
                _kb._log.warning("kanban dispatch: released %s run %s: dispatcher %s is gone and no worker of the "
                                 "run exists", claim.task, claim.run, claim.mark.get("pid"))
        if held:
            _kb._log.warning("kanban dispatch: %d claims of a gone dispatcher wait for the claim TTL: a process "
                             "started after the claim cannot be read, or reads an empty environment", held)
        return released
    except Exception:  # health: allow BLE001 -- logged with its traceback; the TTL sweep still settles these claims
        _kb._log.warning("kanban dispatch: claims of a gone dispatcher not settled this tick", exc_info=True)
        return 0
