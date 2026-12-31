"""Watchdog trip history, self re-arm policy and operator notices for the cron script runner.

t_302ab1e8: a trip used to park the script lane on the gateway until an operator ran
``hermes cron runner rearm`` (one marker sat on disk 20 h), and the only page was the killed jobs'
own rc=-15 failures. Now:

* every trip appends one line to ``<process home>/cron/script_runner_trips.jsonl``: when, the
  blocked phase and the ledger lock holder (``cron.executions.ledger_activity``);
* the runner re-arms itself ``RUNNER_REARM_AFTER_S x trips-in-24h`` after the trip;
* the first ADMITTED tick after a re-arm posts one #logs receipt;
* the second trip inside ``RUNNER_TRIP_WINDOW_S`` pages #alerts through the fleet's episode pager.

Notices start the fleet's own senders (``scripts/notify.py``, ``scripts/lib/episode_pager.py``)
under the running root as a detached process, so the watchdog's ``os._exit`` cannot take one with
it. A missing sender (a hermetic home, a non-fleet install) is a logged no-op; nothing here raises
into the runner.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cron import lanes

logger = logging.getLogger(__name__)

TRIPS_NAME = "script_runner_trips.jsonl"
LOGS_CHAT = "1480525090331561984"  # fleet #logs
PRODUCER = "cron-script-runner-watchdog"
_KEEP_LINES = 200


def trips_path() -> Path:
    from hermes_constants import get_process_hermes_home

    return get_process_hermes_home() / "cron" / TRIPS_NAME


_tlocks: Dict[str, threading.Lock] = {}
_tlocks_guard = threading.Lock()


def _thread_lock(path: Path) -> threading.Lock:
    with _tlocks_guard:
        return _tlocks.setdefault(str(path), threading.Lock())


@contextlib.contextmanager
def _file_lock(path: Path, timeout: float = 5.0):
    """Serialize a read-modify-write of ``path`` across threads and processes (the tripped
    runner records while a restarted one may be replaying). Bounded: on timeout it proceeds
    unlocked and logs, because the recording side runs on the watchdog's way to exit. Yields
    whether both locks were obtained, so a caller that can wait (the replay) skips its write."""
    tlock = _thread_lock(path)
    got_t = tlock.acquire(timeout=timeout)
    if not got_t:
        logger.error("script runner: %s thread lock timed out; proceeding unlocked", path.name)
    locked = got_t
    deadline = time.monotonic() + timeout
    fd = None
    try:
        import fcntl
    except ImportError:  # Windows: in-process lock only
        fcntl = None
    try:
        if fcntl is not None:
            try:
                fd = open(path.with_name(path.name + ".lock"), "a+", encoding="utf-8")  # windows-footgun: ok, lock file is never read
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            logger.error("script runner: %s lock timed out; proceeding "
                                         "unlocked", path.name)
                            locked = False
                            break
                        time.sleep(0.05)
            except OSError:
                logger.error("script runner: %s lock unavailable", path.name, exc_info=True)
                locked = False
        yield locked
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            fd.close()
        if got_t:
            tlock.release()


def record_trip(entry: Dict[str, Any]) -> None:
    """Append one trip line with a single ``O_APPEND`` write: no lock, no read, so it is cheap
    enough for the watchdog thread to finish before its hard ``os._exit`` (t_db4c9214: on a daemon
    thread 3 of 8 trips lost their line), and two writers cannot drop each other's line (Prism
    2777c74d0091). The runner's start bounds the file (``trim_trips``). Never raises."""
    try:
        path = trips_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(entry, sort_keys=True, default=str) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        logger.error("script runner: trip history write failed", exc_info=True)


def trim_trips(lock_timeout: float = 1.0) -> None:
    """Keep the last ``_KEEP_LINES`` lines; a no-op below that. Not while a trip may be recorded:
    ``record_trip`` takes no lock. Never raises."""
    try:
        path = trips_path()
        with _file_lock(path, timeout=lock_timeout):
            lines = path.read_text(encoding="utf-8-sig").splitlines()
            if len(lines) <= _KEEP_LINES:
                return
            from utils import atomic_write_text

            atomic_write_text(path, "\n".join(lines[-_KEEP_LINES:]) + "\n",
                              tmp_prefix=".script_runner_trips_", mode=0o600)
    except FileNotFoundError:
        return
    except Exception:
        logger.error("script runner: trip history trim failed", exc_info=True)


def recent_trips(now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Trips whose ``epoch`` is inside the window. Unreadable lines are skipped."""
    now = time.time() if now is None else now
    try:
        text = trips_path().read_text(encoding="utf-8-sig")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
            if now - float(entry["epoch"]) <= lanes.RUNNER_TRIP_WINDOW_S:
                out.append(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return out


def rearm_delay_s(trips_in_window: int) -> float:
    return float(lanes.RUNNER_REARM_AFTER_S) * max(1, int(trips_in_window))


REQUEUE_NAME = "script_runner_requeue.json"


def _requeue_path() -> Path:
    return trips_path().with_name(REQUEUE_NAME)


def _write_pending(path: Path, items) -> None:
    from utils import atomic_write_text

    atomic_write_text(path, json.dumps(sorted(items)) + "\n",
                      tmp_prefix=".script_runner_requeue_", mode=0o600)


def _pending_items(raw) -> Dict[tuple, float]:
    """``{(home, job_id): trip_epoch}`` from the file's list. A pre-epoch ``[home, job_id]`` row
    gets epoch 0 (no completion can be reconciled against it, so it re-fires as before)."""
    out: Dict[tuple, float] = {}
    for item in raw if isinstance(raw, list) else []:
        try:
            home, job_id, *rest = item
            key = (str(home), str(job_id))
            out[key] = max(out.get(key, 0.0), float(rest[0]) if rest else 0.0)
        except (TypeError, ValueError):
            logger.warning("script runner: dropping malformed pending re-queue %r", item)
    return out


def _read_pending(path: Path) -> Dict[tuple, float]:
    try:
        return _pending_items(json.loads(path.read_text(encoding="utf-8-sig")))
    except FileNotFoundError:
        return {}


SPILL_NAME = "script_runner_requeue.spill.jsonl"


def _append_spill(rows: List[list]) -> None:
    """Write ``rows`` to a spill file of their own, never a read-modify-write (Prism
    e7289429e4e2). The file appears by atomic rename, complete or not at all, so a concurrent fold
    either reads all of it or leaves it for the next start: no copy can be drained while it is
    still being written (Prism 0e39f9048db7)."""
    from utils import atomic_write_text

    spill = _requeue_path().with_name(
        f"{SPILL_NAME}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}")
    atomic_write_text(spill, "".join(json.dumps(row) + "\n" for row in rows),
                      tmp_prefix=".script_runner_requeue_spill_", mode=0o600)


def _fold_spill(path: Path) -> None:
    """Merge spilled rows into ``path``. Caller holds ``_file_lock(path)``. Only the spill files
    read here are removed, and only after the merged file is written, so a failed write leaves them
    for the next start and a spill that appears mid-fold waits for the next one."""
    drains = sorted(path.parent.glob(SPILL_NAME + ".*"))
    if not drains:
        return
    rows = []
    for drain in drains:
        for line in drain.read_text(encoding="utf-8-sig").splitlines():
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
    pending = _read_pending(path)
    for key, epoch in _pending_items(rows).items():
        pending[key] = max(pending.get(key, 0.0), epoch)
    if pending:
        _write_pending(path, [[h, j, e] for (h, j), e in pending.items()])
    for drain in drains:
        with contextlib.suppress(FileNotFoundError):
            drain.unlink()


def record_pending_requeues(items: List[tuple], trip_epoch: Optional[float] = None,
                            lock_timeout: float = 5.0) -> None:
    """``[(home, job_id[, run_start])]`` in flight at a trip, for the restarted runner. Each row is
    stamped with that run's START (``_running_since``), else ``trip_epoch``, so the replay can skip
    a job whose clean completion was recorded after the run began: a worker that already marked
    ``ok`` stays listed as running until its ``finally`` releases it, so a stamp taken at the trip
    would re-fire a finished job (Prism dbe5fc2fa076). Merged with any still pending (newest
    stamp wins), under ``_file_lock``. On a lock timeout the rows go to the append-only spill
    file instead: an unlocked read-modify-write of the shared file could be overwritten by a
    replay commit holding the lock (Prism e7289429e4e2). Never raises."""
    if not items:
        return
    trip_epoch = time.time() if trip_epoch is None else float(trip_epoch)
    rows = []
    for h, j, *rest in items:
        stamp = float(rest[0]) if rest and rest[0] is not None else trip_epoch
        rows.append([str(h), str(j), stamp])
    try:
        path = _requeue_path()
        with _file_lock(path, timeout=lock_timeout) as locked:
            if not locked:
                _append_spill(rows)
                logger.error("script runner: pending re-queue lock timed out; %d row(s) spilled "
                             "to %s for the next start", len(rows), SPILL_NAME)
                return
            pending = _read_pending(path)
            for key, stamp in _pending_items(rows).items():
                # Keep the NEWER stamp: an older snapshot recorded late must not lower the
                # reconciliation threshold (Prism d37c5059edb2).
                pending[key] = max(pending.get(key, 0.0), stamp)
            _write_pending(path, [[h, j, e] for (h, j), e in pending.items()])
    except Exception:
        logger.error("script runner: pending re-queue write failed", exc_info=True)


def _finished_after(job_id: str, trip_epoch: float) -> bool:
    """True when the job already re-fires (a pending marker) or recorded a clean run at or after
    the row's stamp (the killed run's start): the kill raced its completion, so a replay would
    run it twice."""
    from cron.jobs import RESTART_REQUEUE_KEY, _parse_aware, get_job

    job = get_job(job_id)
    if job is None:
        return False
    if job.get(RESTART_REQUEUE_KEY):
        return True
    last = _parse_aware(job.get("last_run_at"))
    return (bool(trip_epoch) and last is not None and last.timestamp() >= trip_epoch
            and job.get("last_status") in ("ok", "delivery_failed"))


def apply_pending_requeues() -> int:
    """Persist one re-fire per job killed by the last trip (``request_restart_requeue``, capped at
    ``RESTART_REQUEUE_MAX``). A job that completed cleanly after the snapshot, or already carries a
    re-fire marker, is skipped. Entries whose re-queue RAISED stay in the file for the next start;
    a refusal (cap, unknown or one-shot job) is final. An unreadable file is left in place.
    Rows spilled by a record that timed out on the lock are folded in first, under the lock
    (Prism e7289429e4e2); without the lock they stay spilled for the next start.
    Returns re-queued."""
    path = _requeue_path()
    try:
        with _file_lock(path) as locked:
            if locked:
                _fold_spill(path)
    except (OSError, ValueError):
        logger.error("script runner: pending re-queue spill fold failed; kept for the next start",
                     exc_info=True)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return 0
    except OSError:
        logger.error("script runner: pending re-queue read failed; kept for the next start",
                     exc_info=True)
        return 0
    try:
        pending = _pending_items(json.loads(text))
    except ValueError:
        bad = path.with_name(path.name + ".bad")
        logger.error("script runner: pending re-queue file is not JSON; moved to %s", bad)
        with contextlib.suppress(OSError):
            path.replace(bad)
        return 0
    from cron.jobs import request_restart_requeue
    from cron.scheduler_provider import _profile_cron_scope

    done = 0
    resolved: Dict[tuple, float] = {}
    for (home, job_id), trip_epoch in pending.items():
        try:
            with _profile_cron_scope(Path(home)):
                if _finished_after(job_id, trip_epoch):
                    logger.warning("Job '%s': finished or already re-queued after the watchdog "
                                   "snapshot; not replayed", job_id)
                elif request_restart_requeue(job_id, "script killed by the runner watchdog"):
                    done += 1
                    logger.warning("Job '%s': killed by the runner watchdog; re-queued to fire "
                                   "once", job_id)
            resolved[(home, job_id)] = trip_epoch
        except Exception:
            logger.warning("watchdog re-queue of %s failed; kept for the next start", job_id,
                           exc_info=True)
    # Commit against the file as it is NOW: drop only what this replay resolved, so a row
    # recorded (or re-stamped by a newer trip) while the replay ran survives.
    try:
        with _file_lock(path) as locked:
            if not locked:
                # A concurrent record may be mid-write; keep the file, the next start replays
                # it (resolved rows are skipped then: re-fire marker or clean run).
                logger.error("script runner: pending re-queue commit skipped (lock timeout); "
                             "file kept for the next start")
                return done
            current = _read_pending(path)
            for key, epoch in resolved.items():
                if key in current and current[key] <= epoch:
                    del current[key]
            if current:
                _write_pending(path, [[h, j, e] for (h, j), e in current.items()])
            else:
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
    except (OSError, ValueError):
        logger.error("script runner: pending re-queue rewrite failed", exc_info=True)
    return done


GATED_NAME = "script_runner_gated_refire.json"


def _gated_path() -> Path:
    return trips_path().with_name(GATED_NAME)


def _read_gated(path: Path) -> List[Dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    return [r for r in raw if isinstance(r, dict) and r.get("job_id")] if isinstance(raw, list) else []


def _write_gated(path: Path, rows: List[Dict[str, Any]]) -> None:
    from utils import atomic_write_text

    if not rows:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    atomic_write_text(path, json.dumps(rows, sort_keys=True) + "\n",
                      tmp_prefix=".script_runner_gated_", mode=0o600)


GATED_SPILL_NAME = "script_runner_gated_refire.spill.json"


def _merge_rows(current: List[Dict[str, Any]], rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Union by ``(home, job_id)``; on a clash the row of the NEWER run (larger ``start``) wins, so
    a spill folded late can never replace a later kill's gate with an older one (Prism
    65ed2a0864c8)."""
    merged = {(r.get("home"), r.get("job_id")): r for r in current}
    for row in rows:
        key = (row.get("home"), row.get("job_id"))
        old = merged.get(key)
        if old is None or float(row.get("start") or 0) >= float(old.get("start") or 0):
            merged[key] = row
    return list(merged.values())


def _read_gated_or_quarantine(path: Path) -> Optional[List[Dict[str, Any]]]:
    """``_read_gated``; a file that is not JSON is moved to ``<name>.bad`` (kept for the
    operator, logged ERROR) and None is returned. An OSError propagates: the caller keeps it."""
    try:
        return _read_gated(path)
    except ValueError:
        bad = path.with_name(path.name + ".bad")
        logger.error("script runner: gated re-fire file %s is not JSON; moved to %s", path, bad)
        with contextlib.suppress(OSError):
            path.replace(bad)
        return None


def _fold_gated_spill(path: Path) -> List[Dict[str, Any]]:
    """Merge spill files into ``path``; caller holds ``_file_lock(path)``. A spill is removed only
    after the merged file holding its rows is written; one that cannot be read is kept (an
    OSError) or quarantined as ``.bad`` (not JSON), never silently dropped (Prism
    fd3f1ffbf3c5)."""
    spills = sorted(path.parent.glob(GATED_SPILL_NAME + ".*"))
    spills = [s for s in spills if not s.name.endswith(".bad")]
    rows = _read_gated_or_quarantine(path) or []
    folded = []
    for spill in spills:
        try:
            got = _read_gated_or_quarantine(spill)
        except OSError:
            logger.error("script runner: gated re-fire spill %s unreadable; kept", spill,
                         exc_info=True)
            continue
        if got is not None:
            rows = _merge_rows(rows, got)
            folded.append(spill)
    if not folded:
        return rows
    _write_gated(path, rows)
    for spill in folded:
        with contextlib.suppress(FileNotFoundError):
            spill.unlink()
    return rows


def record_gated_refires(rows: List[Dict[str, Any]]) -> None:
    """``[{home, job_id, start, members, unsure, unproven, until, unsure_until}]`` for runs the
    bounded skew drain cut but whose tree outlived SIGKILL (t_fa0b5cff). Their re-fire used to be
    dropped for good; now ``apply_gated_refires`` re-fires each once its tree is gone or its
    bounds pass. Written only under the lock; on a lock timeout the rows go to a spill file of
    their own (atomic rename), folded in by the next locked pass (Prism 24de0198b435). Never
    raises."""
    if not rows:
        return
    try:
        path = _gated_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(path) as locked:
            if locked:
                _write_gated(path, _merge_rows(_fold_gated_spill(path), rows))
            else:
                from utils import atomic_write_text

                spill = path.with_name(f"{GATED_SPILL_NAME}.{os.getpid()}."
                                       f"{threading.get_ident()}.{time.time_ns()}")
                atomic_write_text(spill, json.dumps(rows, sort_keys=True) + "\n",
                                  tmp_prefix=".script_runner_gated_spill_", mode=0o600)
                logger.error("script runner: gated re-fire lock timed out; %d row(s) spilled",
                             len(rows))
        logger.warning("script runner: %d re-fire(s) deferred until the surviving tree is gone: "
                       "%s", len(rows), ", ".join(sorted(r["job_id"] for r in rows)))
    except Exception:
        logger.error("script runner: gated re-fire write failed", exc_info=True)


def _members_alive(members) -> bool:
    try:
        import psutil
    except ImportError:
        return False
    for item in members or []:
        try:
            pid, created = int(item[0]), float(item[1])
            proc = psutil.Process(pid)
            if abs(proc.create_time() - created) < 1.0 and proc.status() != psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            continue
        except Exception:
            return True  # cannot tell: keep waiting (the deadline still bounds it)
    return False


def apply_gated_refires(now: Optional[float] = None) -> int:
    """Re-queue each gated row whose tree is gone or whose deadline passed; keep the rest.
    Cheap (one small file, a pid probe per member): safe on every runner cycle. Returns
    re-queued. Never raises."""
    path = _gated_path()
    if not path.exists() and not any(path.parent.glob(GATED_SPILL_NAME + ".*")):
        return 0
    now = time.time() if now is None else now
    done = 0
    try:
        from cron.jobs import request_restart_requeue
        from cron.scheduler_provider import _profile_cron_scope

        with _file_lock(path) as locked:
            if not locked:
                return 0
            keep = []
            for row in _fold_gated_spill(path):
                job_id = str(row["job_id"])
                alive = (_members_alive(row.get("members")) and now < float(row.get("until") or 0)
                         ) or (_members_alive(row.get("unsure"))
                               and now < float(row.get("unsure_until") or 0)
                         ) or (row.get("unproven") and now < float(row.get("until") or 0))
                if alive:
                    keep.append(row)
                    continue
                try:
                    with _profile_cron_scope(Path(row["home"])):
                        if _finished_after(job_id, float(row.get("start") or 0)):
                            logger.warning("Job '%s': finished or already re-queued after the "
                                           "drain kill; gated re-fire dropped", job_id)
                        elif request_restart_requeue(
                                job_id, "script killed by the runner code-skew drain"):
                            done += 1
                            logger.warning("Job '%s': drain-killed tree gone or past its "
                                           "deadline; re-queued to fire once", job_id)
                except Exception:
                    logger.warning("gated re-fire of %s failed; kept", job_id, exc_info=True)
                    keep.append(row)
            _write_gated(path, keep)
    except Exception:
        logger.error("script runner: gated re-fire apply failed", exc_info=True)
    return done


def trip_summary(entry: Dict[str, Any]) -> str:
    holder = (entry.get("ledger") or {}).get("lock_holder") or {}
    held = (f"; ledger lock held by {holder.get('thread')} in {holder.get('label')} "
            f"for {holder.get('held_s')} s") if holder else ""
    return f"tick blocked in {entry.get('phase') or 'unknown'}{held}"


def _script(rel: str) -> Optional[Path]:
    from hermes_constants import get_default_hermes_root

    path = get_default_hermes_root() / rel
    return path if path.is_file() else None


def _detach(argv_tail: List[str], rel: str, what: str) -> bool:
    """Start the fleet sender in its own session and return: the watchdog's ``os._exit`` must not
    take the notice with it. True when it was started."""
    script = _script(rel)
    if script is None:
        logger.warning("script runner %s skipped: %s not found", what, rel)
        return False
    try:
        subprocess.Popen([sys.executable, str(script), *argv_tail], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         # detached-spawn: ok — the notice must outlive the watchdog's os._exit
                         start_new_session=True)
        logger.warning("script runner %s dispatched via %s", what, rel)
        return True
    except Exception:
        logger.error("script runner %s failed", what, exc_info=True)
        return False


def post_logs(text: str) -> bool:
    return _detach(["--channel", "discord", "--target", LOGS_CHAT, "--send", text],
                   "scripts/notify.py", "#logs receipt")


def page_alerts(text: str) -> bool:
    return _detach(["page", "--producer", PRODUCER, "--key", "tripped", "--text", text,
                    "--resolve-text", "✅ cron script runner re-armed itself and ticked under "
                                      "budget; watchdog episode closed"],
                   "scripts/lib/episode_pager.py", "#alerts page")


def clear_alerts() -> bool:
    """Close the pager episode (``quiet`` when none is open)."""
    return _detach(["clear", "--producer", PRODUCER, "--key", "tripped"],
                   "scripts/lib/episode_pager.py", "#alerts episode clear")
