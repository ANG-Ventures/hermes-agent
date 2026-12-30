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

Anything unsure leaves the claim to the TTL sweep (``release_stale_claims``), as before: an unmarked claim (a claim
by hand, ``spawn_now``, a tick given a caller's ``spawn_fn``, a board written by older code), a dispatcher still
running, a run with a ``spawned`` or ``heartbeat`` event, a process of this user that can be read neither by
environment nor by command line.

Not covered: a reservation booked for a card the dead tick had not claimed yet (one row at most per kill) keeps
its TTL, and so does the row of a worker found here whose ``worker_allocated`` event was never written.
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

MARK = "dispatcher"
BASIS = "dispatcher_gone"
# A run with one of these has (or had) a worker the board knows: the TTL sweep and the crash sweep judge it.
_WORKER_EVENTS = ("spawned", "heartbeat", "worker_registered")


@functools.lru_cache(maxsize=4)
def _own(pid: int) -> dict:
    return {"pid": pid, "fingerprint": _kbd._process_fingerprint(pid)}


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
        out.append(_Claim(row["id"], int(row["current_run_id"]), row["claim_lock"], row, m))
    return out


def _has_event(conn: sqlite3.Connection, task: str, run: int, kinds: tuple) -> bool:
    return any(_kb._latest_event(conn, task, kind, run) is not None for kind in kinds)


def _workers(claims: list[_Claim]) -> Optional[dict[tuple[str, str], list[int]]]:
    """Live pids per ``(card, run)`` whose environment names that run, in one pass over the process table.
    None = a process of ours could be read neither by environment nor by command line: nothing is proven."""
    found: dict[tuple[str, str], list[int]] = {(c.task, str(c.run)): [] for c in claims}
    cards = {c.task for c in claims}
    geteuid = getattr(os, "geteuid", None)
    euid = geteuid() if geteuid is not None else None
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "status", "uids"]):
        info = proc.info
        if info["pid"] == me or info["pid"] <= 1 or info.get("status") == psutil.STATUS_ZOMBIE:
            continue
        try:
            env = proc.environ()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except Exception:  # health: allow BLE001 -- psutil on macOS raises SystemError too; judged by uid and argv below
            uids = info.get("uids")
            if euid is not None and uids is not None and getattr(uids, "effective", euid) != euid:
                continue        # workers are started as this user
            try:
                argv = " ".join(proc.cmdline())
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except Exception:  # health: allow BLE001 -- unreadable both ways: it could be the worker
                return None
            if any(card in argv for card in cards):
                return None     # names a card we would release, and its run cannot be read
            continue
        key = (env.get("HERMES_KANBAN_TASK"), env.get("HERMES_KANBAN_RUN_ID"))
        if key in found:
            found[key].append(int(info["pid"]))
    return found


def _leader(pids: list[int]) -> int:
    """The worker among its own children: it was started as a session leader."""
    for pid in sorted(pids):
        try:
            if os.getsid(pid) == pid:
                return pid
        except (OSError, AttributeError):
            continue
    return min(pids)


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
        _kbd._record_task_failure(conn, claim.task, error, outcome="reclaimed", failure_limit=failure_limit,
                                  release_claim=False, end_run=False,
                                  event_payload_extra={"worker_pid": None, "retry_status": retry})
    return True


def recover(conn: sqlite3.Connection, *, failure_limit: Optional[int] = None) -> int:
    """Settle the claims a gone dispatcher left on this board; the number released. Never raises into the tick:
    what it cannot settle waits for the TTL sweep."""
    try:
        claims = _left(conn)
        if not claims:
            return 0
        workers = _workers(claims)
        if workers is None:
            _kb._log.warning("kanban dispatch: %d claims of a gone dispatcher wait for the claim TTL: a process of "
                             "this user can be read neither by environment nor by command line", len(claims))
            return 0
        released = 0
        for claim in claims:
            pids = workers[(claim.task, str(claim.run))]
            if pids:
                pid = _leader(pids)
                kept = _kbd.adopt_worker_pid(conn, claim.task, claim.run, pid, claim_lock=claim.lock)
                _kb._log.warning("kanban dispatch: %s run %s was started by dispatcher %s, which is gone before it "
                                 "wrote the worker's pid; worker %s %s", claim.task, claim.run,
                                 claim.mark.get("pid"), pid, "keeps the claim" if kept else "no longer holds it")
            elif _release(conn, claim, failure_limit):
                released += 1
                _kb._log.warning("kanban dispatch: released %s run %s: dispatcher %s is gone and no worker of the "
                                 "run exists", claim.task, claim.run, claim.mark.get("pid"))
        return released
    except Exception:  # health: allow BLE001 -- logged with its traceback; the TTL sweep still settles these claims
        _kb._log.warning("kanban dispatch: claims of a gone dispatcher not settled this tick", exc_info=True)
        return 0
