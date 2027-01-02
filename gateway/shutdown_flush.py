"""Flush pending messages and agent transcripts to disk before shutdown to prevent data loss.

When FTS5 corruption blocks ``INSERT INTO messages``, ``_pending_messages`` and the live
``agent._session_messages`` are the only surviving copies; shutdown ``.clear()`` would drop them.
All hooks write atomic JSON payloads under ``<hermes_home>/pending_messages/``:
``flush_pending_to_file`` / ``flush_overflow_to_file`` (queue head / FIFO tail, before clear),
``recover_pending_to_db`` (at startup, before resume turns; replays via ``messages.append``,
deletes each file on success), ``flush_agent_history_to_file`` (DB flush raised),
``spool_dropped_transcript_message`` / ``drain_transcript_spool``.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import itertools
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from gateway import host_pin
from hermes_dir_acl import make_user_dir
from persistence.core.errors import PersistenceError

logger = logging.getLogger(__name__)

# Reason tag for transcript messages dropped by the in-memory pending cap during live
# operation. Payloads carry the full transcript message dict for verbatim replay.
# See #78182.
TRANSCRIPT_CAP_DROP_REASON = "transcript_cap_drop"
# Reason tag for agent-history snapshots: kept for manual operator recovery, never replayed.
AGENT_HISTORY_REASON = "shutdown-with-unpersisted-agent-history"
# Suffix for a spool file whose row the database rejected; no replay glob matches it.
QUARANTINE_SUFFIX = ".bad"
# Monotonic tiebreaker so same-second spool files replay in drop order.
_TRANSCRIPT_SPOOL_SEQ = itertools.count()
# Spool files whose row was written but which could not be deleted. Replaying one again would write
# its row twice, so both replay passes skip it for the rest of this process.
_REPLAYED_UNREMOVABLE: set[Path] = set()


def _get_flush_dir():
    """Return the pending-messages flush directory under the active HERMES_HOME."""
    from hermes_constants import get_hermes_home
    flush_dir = get_hermes_home() / "pending_messages"
    from hermes_constants import assert_named_profile_home_live
    assert_named_profile_home_live(flush_dir)
    make_user_dir(flush_dir, parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(flush_dir, 0o700)
    return flush_dir


def _write_payload(flush_dir: Path, payload: dict[str, Any]) -> Path:
    """Atomically write one private, uniquely named recovery payload; return its path."""
    from utils import atomic_json_write
    final_path = flush_dir / f"pending-{uuid.uuid4().hex}.json"
    atomic_json_write(final_path, payload, mode=0o600, default=str)
    if os.name == "posix":
        # Persist the directory entry too; keep the published file (the only recovery copy) even if
        # fsync fails.
        try:
            directory_fd = os.open(flush_dir, os.O_RDONLY)
        except OSError as exc:
            logger.debug("Failed to fsync pending-message directory: %s", exc)
        else:
            try:
                os.fsync(directory_fd)
            except OSError as exc:
                logger.debug("Failed to fsync pending-message directory: %s", exc)
            finally:
                os.close(directory_fd)
    return final_path


# ---------------------------------------------------------------------------
# Off-loop spool lane
# ---------------------------------------------------------------------------
#
# ``spool_dropped_transcript_message`` runs on the LIVE transcript-append path
# (``SessionStore._append_to_transcript_serialized``), which coroutines such as
# the Telegram ``_handle_text_message`` / ``_handle_media_message`` /
# ``_handle_location_message`` handlers and the runner's ``_handle_message*``
# reach synchronously.  ``_write_payload`` ends in an mkstemp + fsync +
# ``os.replace`` whose tail is unbounded under filesystem pressure, so on a
# loop thread it stalls every other task in the process -- the same class as
# the 2026-09-20 incident, measured here at 0.430s for a 0.3s rename.
#
# The spool is a BEST-EFFORT durability backstop for a message the in-memory
# cap already evicted, so latency may be traded for loop liveness.  A single
# FIFO worker preserves drop order (the replay sort is (ts, seq, name), and
# ``seq`` is assigned at submit time on the caller's thread, so ordering is
# fixed before the lane ever runs).  The drain fences the lane first, so a
# queued write can never land after its own replay scanned the directory.
_SPOOL_LANE: Optional[ThreadPoolExecutor] = None
_SPOOL_LANE_LOCK = threading.Lock()
_SPOOL_LANE_STATE = threading.local()
# Submit/complete sequence counters. ``fence_spool_lane`` captures the submit
# counter and waits for the completion counter to reach it, so it waits for
# exactly the work queued BEFORE the call -- not for global quiescence, which
# a steady arrival rate could delay indefinitely.
_SPOOL_PROGRESS = threading.Condition(threading.Lock())
_SPOOL_SUBMITTED = 0
_SPOOL_COMPLETED = 0


def _get_spool_lane() -> ThreadPoolExecutor:
    """The single FIFO worker that owns every off-loop spool write."""
    global _SPOOL_LANE
    with _SPOOL_LANE_LOCK:
        if _SPOOL_LANE is None:
            _SPOOL_LANE = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="transcript-spool"
            )
        return _SPOOL_LANE


def _loop_is_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _on_spool_lane() -> bool:
    return getattr(_SPOOL_LANE_STATE, "in_lane", False)


def _run_on_spool_lane(payload: dict[str, Any]) -> None:
    """Lane body: perform the real write, then publish completion."""
    global _SPOOL_COMPLETED
    _SPOOL_LANE_STATE.in_lane = True
    try:
        _write_payload(_get_flush_dir(), payload)
    except Exception as exc:
        logger.debug(
            "Off-loop spool write failed for %s: %s",
            payload.get("session_key"), exc,
        )
    finally:
        _SPOOL_LANE_STATE.in_lane = False
        with _SPOOL_PROGRESS:
            _SPOOL_COMPLETED += 1
            _SPOOL_PROGRESS.notify_all()


def _submit_spool_write(payload: dict[str, Any]) -> None:
    """Queue one payload on the FIFO lane."""
    global _SPOOL_SUBMITTED
    with _SPOOL_PROGRESS:
        _SPOOL_SUBMITTED += 1
    _get_spool_lane().submit(_run_on_spool_lane, payload)


def fence_spool_lane(timeout: float = 30.0) -> bool:
    """Block until every write queued BEFORE this call has landed.

    Returns ``True`` when that work drained within *timeout*.  A no-op when
    called from the lane thread itself, so a lane-initiated drain cannot
    deadlock waiting on its own completion.
    """
    if _on_spool_lane():
        return True
    with _SPOOL_PROGRESS:
        target = _SPOOL_SUBMITTED
        return _SPOOL_PROGRESS.wait_for(
            lambda: _SPOOL_COMPLETED >= target, timeout=timeout
        )


def _fence_spool_lane_at_exit() -> None:
    """Drain queued spool writes before the interpreter tears down.

    The lane exists to keep an unbounded rename off the event loop, but the
    payloads it carries are messages the in-memory cap already evicted -- if
    the process exits with work still queued, that data is gone for good.

    ``atexit`` alone is NOT sufficient: the gateway's own exit funnel
    (``gateway.run._exit_after_graceful_shutdown``) ends in ``os._exit``,
    which bypasses ``atexit`` entirely -- measured, the queued payload was
    lost 5/5 at every hold >= 0.1s on that path.  That funnel therefore calls
    :func:`fence_lanes_for_hard_exit` explicitly, beside its other hand-rolled
    ``atexit`` replacements.  This registration still covers the paths that DO
    finalize the interpreter (``sys.exit``, an unhandled exception, an
    embedding host), and is idempotent with the explicit call.
    """
    if not fence_spool_lane(timeout=10.0):
        logger.warning(
            "Transcript spool lane did not drain within 10s at exit; "
            "queued cap-dropped message(s) may be lost"
        )


atexit.register(_fence_spool_lane_at_exit)


def _flush_value(flush_dir: Path, kind: str, session_key: str, value: Any, **extra: Any) -> bool:
    """Serialise and write one pending value; return True when a payload was written."""
    try:
        serialised = _serialise_value(value, _owner_of(session_key, value))
        if serialised is None:
            return False
        source = _source_dict(value)
        if source is not None:
            extra["source"] = source
        _write_payload(flush_dir, {"session_key": session_key, **extra, "data": serialised})
        return True
    except Exception as exc:
        logger.debug("Failed to flush %s message for %s: %s", kind, session_key, exc)
        return False


def _owned_by(home: Any) -> Any:
    """What ``inbound_record`` asks whose card mask applies: the profile at *home*; None = the one in scope."""
    from agent.runtime_scope import bind_profile_scope
    return home and SimpleNamespace(_profile_scope_for_source=lambda _source: bind_profile_scope(home, hydrate_secrets=False))


def _owner_of(session_key: str, value: Any) -> Any:
    """``_owned_by`` the profile a pending *value* is for: one shutdown flushes the messages of every served profile."""
    from gateway.session_identity import identity_of
    from session_keys import profile_from_session_key
    source = getattr(value, "source", None)
    if (identity := identity_of(source)) is not None:
        return _owned_by(identity.runtime_home)
    named = getattr(source, "profile", None)
    if not named and (named := profile_from_session_key(session_key)) == "default":
        return None   # ``agent:main:`` is every profile's own key: the gateway that queued it
    return owner_named(named)


def owner_named(name: Any) -> Any:
    """``_owned_by`` the profile *name*; None = the one in scope, also for a name no profile has."""
    from hermes_cli.profiles import get_profile_dir, profile_exists
    return _owned_by(get_profile_dir(name)) if isinstance(name, str) and name and profile_exists(name) else None


def _source_dict(value: Any) -> Optional[dict[str, Any]]:
    """The event's ``SessionSource`` as a dict, so boot recovery can derive the store's key (#136189).

    The slot key a value was queued under follows the adapter's own isolation flags
    (``PlatformConfig.extra``), which may differ from the gateway-wide ones the store routes by.
    Recording the source defers that derivation to boot, where the store can read what it needs;
    shutdown must not wait on the database to save the only copy.
    """
    to_dict = getattr(getattr(value, "source", None), "to_dict", None)
    if not callable(to_dict):
        return None
    source = to_dict()
    return source if isinstance(source, dict) and _json_safe(source) else None


def flush_pending_to_file(pending: dict[str, Any], *, reason: str = "shutdown") -> int:
    """Serialise non-empty ``_pending_messages`` slots (``MessageEvent`` or str); return count."""
    if not pending:
        return 0
    flush_dir, ts, flushed = _get_flush_dir(), int(time.time()), 0
    for session_key, value in list(pending.items()):
        if value is not None:
            flushed += _flush_value(flush_dir, "pending", session_key, value, reason=reason, ts=ts)
    if flushed:
        logger.info("Flushed %d pending message(s) to %s (reason=%s)", flushed, flush_dir, reason)
    return flushed


def flush_overflow_to_file(overflow_by_session: dict[str, Any], *, reason: str = "shutdown") -> int:
    """Serialise the FIFO overflow tails (``queued_events``) to disk; return events flushed.

    The adapter slot holds the queue head and ``SessionState.conversation.queued_events`` the
    tail; both must survive restart. Each event is its own payload in the slot-flush shape so
    ``recover_pending_to_db`` replays them unchanged; ``seq`` preserves arrival order per session.
    """
    if not overflow_by_session:
        return 0
    flush_dir, ts, flushed = _get_flush_dir(), int(time.time()), 0
    for session_key, events in list(overflow_by_session.items()):
        if not session_key or not events:
            continue
        for seq, value in enumerate(list(events)):
            if value is not None:
                flushed += _flush_value(flush_dir, "overflow", session_key, value, reason=reason,
                                        ts=ts, seq=seq)
    if flushed:
        logger.info("Flushed %d queued overflow message(s) to %s (reason=%s)", flushed, flush_dir,
                    reason)
    return flushed
# ---------------------------------------------------------------------------
# Off-loop shutdown-flush lane
# ---------------------------------------------------------------------------
#
# Deliberately a SEPARATE executor from ``_SPOOL_LANE`` above, and deliberately
# not ``asyncio.to_thread``:
#
# * not the loop's default executor (which is what ``to_thread`` uses) —
#   that pool is shared with every other ``to_thread`` caller in the process,
#   and the shutdown path is precisely when it is busiest.  Measured: with the
#   default executor saturated, the flush was still QUEUED when the
#   per-adapter deadline fired and the payload never reached disk
#   (``payload files on disk: 0``).
# * not the spool lane — that lane carries a FIFO backlog of cap-dropped
#   transcript messages, and queueing shutdown behind it would couple the
#   shutdown deadline to an unrelated arrival rate.
_FLUSH_LANE: Optional[ThreadPoolExecutor] = None
_FLUSH_LANE_LOCK = threading.Lock()
_FLUSH_LANE_STATE = threading.local()
_FLUSH_PROGRESS = threading.Condition(threading.Lock())
_FLUSH_SUBMITTED = 0
_FLUSH_COMPLETED = 0


def _get_flush_lane() -> ThreadPoolExecutor:
    """The single worker that owns every off-loop pending-message flush."""
    global _FLUSH_LANE
    with _FLUSH_LANE_LOCK:
        if _FLUSH_LANE is None:
            _FLUSH_LANE = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="shutdown-flush"
            )
        return _FLUSH_LANE


def _on_flush_lane() -> bool:
    return getattr(_FLUSH_LANE_STATE, "in_lane", False)


def _run_on_flush_lane(pending: dict[str, Any], reason: str) -> int:
    """Lane body: perform the real flush, then publish completion."""
    global _FLUSH_COMPLETED
    _FLUSH_LANE_STATE.in_lane = True
    try:
        return flush_pending_to_file(pending, reason=reason)
    finally:
        _FLUSH_LANE_STATE.in_lane = False
        with _FLUSH_PROGRESS:
            _FLUSH_COMPLETED += 1
            _FLUSH_PROGRESS.notify_all()


def fence_flush_lane(timeout: float = 30.0) -> bool:
    """Block until every flush queued BEFORE this call has landed.

    Returns ``True`` when that work drained within *timeout*.  A no-op when
    called from the lane thread itself, so a lane-initiated drain cannot
    deadlock waiting on its own completion.
    """
    if _on_flush_lane():
        return True
    with _FLUSH_PROGRESS:
        target = _FLUSH_SUBMITTED
        return _FLUSH_PROGRESS.wait_for(
            lambda: _FLUSH_COMPLETED >= target, timeout=timeout
        )


def _fence_flush_lane_at_exit() -> None:
    """Drain queued pending-message flushes before the interpreter exits.

    A flush that is still in the lane when the process goes away takes the
    only surviving copy of those messages with it (#72680).

    ``atexit`` alone is NOT sufficient -- see
    :func:`_fence_spool_lane_at_exit`.  The gateway hard-exits through
    ``os._exit``, which never runs this; the explicit
    :func:`fence_lanes_for_hard_exit` call in that funnel is what covers the
    cancelled-at-deadline case where nobody is left to await the write.
    """
    if not fence_flush_lane(timeout=10.0):
        logger.warning(
            "Pending-message flush lane did not drain within 10s at exit; "
            "queued pending message(s) may be lost"
        )


atexit.register(_fence_flush_lane_at_exit)


_HARD_EXIT_FENCES: list[tuple[str, Any]] = []
_HARD_EXIT_FENCES_LOCK = threading.Lock()


def register_hard_exit_fence(name: str, fence) -> None:
    """Declare a durability lane that the hard-exit funnel must drain.

    ``gateway.run._exit_after_graceful_shutdown`` ends in ``os._exit`` and so
    hand-rolls every cleanup that would otherwise be an ``atexit`` handler.
    A lane whose queued work is UNRECOVERABLE (a lost payload, unlike a
    stranded lock or socket, has no next-boot recovery) must be one of them.

    This is a registry rather than a hard-coded call list because the lanes do
    not all live in this module: ``gateway/platforms/weixin.py`` owns a third
    one carrying the long-poll cursor and account credentials.  A per-module
    inventory in the funnel would have to be edited by whoever adds the fourth,
    and nothing would fail if they forgot.  Registering beside the
    ``atexit.register`` call means the wiring cannot be half-done.

    *fence* takes a ``timeout`` keyword and returns ``True`` when the work
    queued before the call has landed.  Registration is idempotent by *name*,
    so a re-imported module does not double-drain.
    """
    with _HARD_EXIT_FENCES_LOCK:
        if any(existing == name for existing, _ in _HARD_EXIT_FENCES):
            return
        _HARD_EXIT_FENCES.append((name, fence))


def fence_lanes_for_hard_exit(timeout: float = 10.0) -> bool:
    """Drain EVERY registered durability lane for an exit that skips ``atexit``.

    ``gateway.run._exit_after_graceful_shutdown`` ends in ``os._exit`` to stay
    wedge-proof (#53107), and therefore hand-rolls every cleanup that would
    otherwise be an ``atexit`` handler.  This is that replacement for the
    durability lanes.  Without it the shielded write introduced for the
    deadline-cancel path never lands: measured on the production funnel,
    payload files on disk after process death were 0/5 at every hold, against
    5/5 on a ``sys.exit`` control.  The weixin lane measured identically
    (0 vs 1 payload at hold >= 0.5s) before it was registered here.

    *timeout* is the budget for the call as a WHOLE, not per lane.  The fences
    run in sequence, so passing it to each would make the real worst case
    ``len(lanes) * timeout`` -- measured 4.01s for a 2.0s request across two
    lanes before this was a shared deadline.  That matters here and nowhere
    else: this runs inside the funnel whose entire reason to exist is that a
    wedged thread must not be able to hold shutdown open (#53107).  A wedged
    lane therefore spends the budget and leaves the rest a non-negative
    remainder, which fences instantly if those lanes are already idle.

    Returns ``True`` only when every lane drained within *timeout*.  Safe and
    idempotent: a drained lane fences instantly, and calling it from a lane
    thread is a no-op rather than a deadlock.
    """
    deadline = time.monotonic() + timeout
    with _HARD_EXIT_FENCES_LOCK:
        fences = list(_HARD_EXIT_FENCES)
    ok = True
    # Every lane, unconditionally -- no short-circuit, or a wedged early lane
    # would silently skip the drain of the ones behind it.
    for name, fence in fences:
        try:
            if not fence(timeout=max(0.0, deadline - time.monotonic())):
                ok = False
        except Exception as exc:  # a broken fence must not wedge the funnel
            logger.debug("hard-exit fence %s failed: %s", name, exc)
            ok = False
    return ok


register_hard_exit_fence("flush", fence_flush_lane)
register_hard_exit_fence("spool", fence_spool_lane)



async def flush_pending_to_file_async(
    pending: dict[str, Any],
    *,
    reason: str = "shutdown",
    drain: bool = False,
) -> int:
    """Event-loop-safe :func:`flush_pending_to_file`.

    Both production callers are coroutines on the shutdown path —
    ``BasePlatformAdapter.cancel_background_tasks`` and the runner's
    ``_stop_impl_body`` — and the flush runs one ``_write_payload`` per
    pending session, each ending in an mkstemp + fsync + ``os.replace``
    whose tail is unbounded under filesystem pressure.  On the loop thread
    that stalls every other task in the process: the remaining adapters
    still draining, the shutdown watchdog's heartbeat, the drain deadline
    itself.  Measured with a single rename held for 0.3s, the on-loop
    flush let the loop tick **0** times; on the lane, 31.

    Unlike the transcript spool lane this does NOT queue and return.  These
    payloads are the only surviving copy of user messages the DB could not
    take (#72680), and the caller is about to ``.clear()`` the dict they
    came from — so the caller must not resume until the write has landed.

    Pass ``drain=True`` to make the take atomic.  Offloading introduced an
    await point the synchronous form never had, and a message that arrives
    during that await is not in the snapshot — so a caller that clears
    *after* the await destroys it (``base.py:7994`` / ``run.py:10605`` /
    ``yuanbao.py:1115`` all re-populate the slot during teardown).  With
    ``drain=True`` the snapshot and the clear happen together, before any
    await, so a late arrival lands in a now-empty slot and is still there
    for a later flush.  The clear belongs HERE rather than at each call
    site: it is the await that creates the window, and only this function
    knows where the await is.

    Durability must survive cancellation.  ``cancel_background_tasks()`` is
    awaited through ``_bounded_adapter_teardown`` /
    ``_await_adapter_cleanup_with_timeout``, which ``task.cancel()``s it at
    the per-adapter deadline — an await point the synchronous form never
    had.  So the lane work is ``shield``-ed: the awaiter unwinds as
    ``CancelledError`` (the deadline still forces shutdown forward), while
    the already-snapshotted payload still reaches disk.  That write is
    fenced by ``fence_lanes_for_hard_exit`` in
    ``gateway.run._exit_after_graceful_shutdown`` — NOT by ``atexit``,
    which the gateway's ``os._exit`` never runs.

    Returns the number of sessions flushed; 0 if the offload itself fails,
    matching the best-effort contract of the sync form.
    """
    if not pending:
        return 0
    # Snapshot on the caller's thread: the worker must not read a dict the
    # caller may mutate (adapter teardown clears it right after this await),
    # and the snapshot is what makes the shielded write safe to outlive us.
    snapshot = dict(pending)
    if drain:
        # Atomic with the snapshot above: no await between them, so nothing
        # can arrive into the slot and be lost to a clear it predates.
        pending.clear()
    global _FLUSH_SUBMITTED, _FLUSH_COMPLETED
    try:
        with _FLUSH_PROGRESS:
            _FLUSH_SUBMITTED += 1
        future = _get_flush_lane().submit(
            _run_on_flush_lane, snapshot, reason
        )
    except Exception as exc:
        logger.debug("Pending-message flush offload failed: %s", exc)
        with _FLUSH_PROGRESS:
            _FLUSH_COMPLETED += 1
            _FLUSH_PROGRESS.notify_all()
        return 0
    try:
        return await asyncio.shield(asyncio.wrap_future(future))
    except asyncio.CancelledError:
        # The lane keeps the snapshot and finishes the write; the exit fence
        # guarantees it lands.  Cancellation must still propagate so the
        # shutdown deadline behaves exactly as it did pre-offload.
        raise
    except Exception as exc:
        logger.debug("Pending-message flush failed: %s", exc)
        return 0


# Reason tag for transcript messages dropped by the in-memory pending cap
# during live operation (#78182). These payloads carry the full transcript
# message dict so they can be replayed verbatim once the DB recovers.
TRANSCRIPT_CAP_DROP_REASON = "transcript_cap_drop"

# Returned when the durable write was handed to the off-loop lane instead of
# being performed inline.  A Path subclass (not a bare sentinel object) so
# every existing caller's `is not None` / logging / truthiness handling keeps
# working unchanged; it names the queue rather than a file that exists yet.
class _QueuedSpool(type(Path())):  # type: ignore[misc]
    """Marker path meaning 'ordered on the spool lane, not yet written'."""

    __slots__ = ()


SPOOL_QUEUED = _QueuedSpool("<queued on the transcript spool lane>")


def spool_dropped_transcript_message(  # noqa: atomic-write-on-loop loop-conditional dispatch: the durable write runs on the FIFO spool lane whenever a loop is running
    session_id: str,
    message: dict[str, Any],
) -> Optional[Path]:
    """Spool a transcript message evicted by the runtime pending cap.

    Uses the same on-disk pending spool as :func:`flush_pending_to_file`
    (one atomic JSON payload per message under
    ``<hermes_home>/pending_messages/``), so a runtime cap rotation no
    longer silently discards user data while the process stays up
    (#78182).

    On a thread with a running event loop the write is handed to the FIFO
    spool lane instead of being performed inline: this runs on the live
    transcript-append path that inbound-message coroutines drive, and the
    mkstemp+fsync+rename tail is unbounded under filesystem pressure.  In
    that case the return value is :data:`SPOOL_QUEUED` -- the payload is
    ordered and will land, but no path exists yet.

    Returns the written spool path, :data:`SPOOL_QUEUED` when the write was
    handed to the lane, or ``None`` when spooling failed -- callers must
    degrade to the previous drop-and-log behaviour.
    """
    try:
        payload = {
            "session_key": session_id,
            "reason": TRANSCRIPT_CAP_DROP_REASON,
            "ts": int(time.time()),
            # Assigned HERE, on the caller's thread, so drop order is fixed
            # before the lane runs and the replay sort stays correct.
            "seq": next(_TRANSCRIPT_SPOOL_SEQ),
            "data": {
                "session_id": session_id,
                "message": message,
            },
        }
        if _loop_is_running() and not _on_spool_lane():
            _submit_spool_write(payload)
            return SPOOL_QUEUED
        return _write_payload(_get_flush_dir(), payload)
    except Exception as exc:
        logger.debug("Failed to spool cap-dropped transcript message for %s: %s", session_id, exc)
        return None


def transcript_spool_names(owner: str) -> bool:
    """Whether a spooled transcript message is the accepted input *owner* (``gateway_input_owner``, unique). Only a
    look: nothing is created, and a spool that cannot be read names nobody, as a row the database can take does
    not wait for it."""
    return any(True for _ in _spooled_with(owner))


def spooled_transcript(session_id: str) -> list[dict[str, Any]]:
    """The transcript messages of *session_id* in the spool, in drop order. A look, as ``transcript_spool_names``."""
    found = [(_spool_sort_key(payload, name), payload["data"]["message"]) for name, payload in _spooled_with(session_id)
             if payload.get("session_key") == session_id and isinstance((payload.get("data") or {}).get("message"), dict)]
    return [message for _key, message in sorted(found, key=lambda entry: entry[0])]


def _spooled_with(text: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """``(file name, payload)`` of each spooled transcript message that holds *text* anywhere."""
    from hermes_constants import get_hermes_home
    fence_spool_lane()
    try:
        files = list((get_hermes_home() / "pending_messages").glob("pending-*.json"))
    except OSError as exc:
        logger.warning("The transcript spool cannot be read: %s", exc)
        return
    for path in files:
        if path in _REPLAYED_UNREMOVABLE:
            continue
        try:
            held = path.read_text(encoding="utf-8-sig")
            payload = json.loads(held) if text in held else None
        except (OSError, ValueError):   # gone since the listing, or no payload
            continue
        if isinstance(payload, dict) and payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON:
            yield path.name, payload


def drain_transcript_spool(session_id: str, replay, *, db_known_failing: bool = False) -> tuple[int, int]:
    """Replay cap-dropped transcript messages spooled for *session_id*; return ``(replayed,
    remaining)``. ``replay(message_dict)`` runs per message in drop order; a spool file is deleted
    only after its replay succeeds. The first failure stops the drain (the DB is likely still
    unhealthy) and keeps the rest for retry, unless the DB rejected that row's own values
    (:func:`is_row_rejection`): it is quarantined and the drain goes on. With ``db_known_failing``
    (the caller's last write already failed and is being logged/escalated) a replay failure is
    expected and logs at DEBUG, so a stalled session does not add one WARNING per append on top of
    its ERROR (#114266).
    """
    # Any write already queued on the lane belongs to THIS session's history
    # and must be on disk before the directory scan below, or the replay
    # would miss it and the lane would then publish it behind the drain --
    # resurrecting a message the caller believes it already replayed.
    if not fence_spool_lane():
        logger.warning(
            "Transcript spool lane did not drain before replay for %s; "
            "queued message(s) will be replayed on a later drain",
            session_id,
        )
    try:
        candidates = list(_get_flush_dir().glob("pending-*.json"))
    except Exception as exc:
        logger.debug("Cannot scan transcript spool: %s", exc)
        return 0, 0
    entries = []
    for path in candidates:
        if path in _REPLAYED_UNREMOVABLE:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        # A parseable non-object file (scalar/list) cannot be attributed to any session: skip it
        # like unparseable JSON instead of letting ``.get`` abort the whole drain.
        if (not isinstance(payload, dict)
                or payload.get("reason") != TRANSCRIPT_CAP_DROP_REASON
                or payload.get("session_key") != session_id):
            continue
        message = (payload.get("data") or {}).get("message")
        if not isinstance(message, dict):
            logger.warning("Removing structurally invalid transcript spool file %s", path)
            path.unlink(missing_ok=True)
            continue
        entries.append((_spool_sort_key(payload, path.name), path, message))
    ordered, replayed, remaining = sorted(entries, key=lambda e: e[0]), 0, 0
    for idx, (_key, path, message) in enumerate(ordered):
        try:
            replay(message)
        except Exception as exc:
            if is_row_rejection(exc):  # no retry can write it, so it must not hold the session back
                _quarantine_spool_file(path, session_id, exc)
                continue
            (logger.debug if db_known_failing else logger.warning)(
                "Replay of spooled transcript message %s for %s failed; "
                "keeping spool file for retry: %s", path, session_id, exc)
            remaining = len(ordered) - idx
            break
        _remove_replayed(path, session_id)
        replayed += 1
    if replayed:
        logger.info("Replayed %d spooled transcript message(s) for %s after DB recovery", replayed,
                    session_id)
    return replayed, remaining


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value)
        return True
    except (TypeError, ValueError):
        return False


def _serialise_value(value: Any, owner: Any = None) -> Optional[dict]:
    """Convert a pending message value to a JSON-serialisable dict, masked as *owner* (``_owner_of``) masks it."""
    from gateway.inbound_record import row_content
    if hasattr(value, "text"):  # MessageEvent-like object
        result: dict[str, Any] = {"text": row_content(getattr(value, "text", ""), owner)}
        for attr in ("session_id", "platform", "sender_id", "sender_name", "reply_to", "media",
                     "raw_event"):
            val = getattr(value, attr, None)
            if val is not None:
                result[attr] = val if _json_safe(val) else str(val)
        return result
    if isinstance(value, str):  # runner-level _pending_messages
        return {"text": row_content(value, owner)}
    if isinstance(value, dict) and _json_safe(value):
        return value
    return {"text": str(value)}


def _sort_number(value: Any) -> float:
    """Coerce a spool ordering field to a float; unusable values sort first.

    Ordering fields are read back from JSON on disk and may be missing or
    corrupt.  A sort key that mixes ``str`` and ``int`` raises ``TypeError``
    and would abort the entire recovery pass, so anything non-numeric is
    normalised to ``0.0``.  So is a JSON integer too large for a float
    (``float(10**400)`` raises ``OverflowError``) and a NaN/Infinity literal
    (NaN compares false both ways and would scramble the sort).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        number = float(value)
    except OverflowError:
        return 0.0
    return number if math.isfinite(number) else 0.0


def _spool_sort_key(payload: dict[str, Any], name: str) -> tuple:
    """Drop-order key ``(ts, seq, filename)`` for one spool payload. The live drain and the restart
    pass both sort on it, so they replay a session's files in the same order."""
    # seq is per process (_TRANSCRIPT_SPOOL_SEQ) and ts has one-second resolution, so files two
    # processes spool in the same second can interleave; within one process the order is exact.
    # Slot heads have no seq and overflow tails start at zero, so a missing seq sorts as -1.
    return _sort_number(payload.get("ts")), _sort_number(payload.get("seq", -1)), name


def is_row_rejection(exc: BaseException) -> bool:
    """True when the database refused this row's own values, so no retry can succeed: a value sqlite
    cannot bind (an unsupported type, or an int outside 64 bits), or a malformed field that fails
    before the write. Lock, I/O, corruption and routing failures stay retryable, and so do constraint
    failures, which can be session-wide. Only a binding message counts among sqlite errors:
    ``InterfaceError("no more rows available")`` is WAL contention that the store retries and
    re-raises unchanged once its patience runs out. A storage interface error raised from a sqlite
    error is judged by that sqlite error."""
    if isinstance(exc, PersistenceError) and isinstance(exc.__cause__, sqlite3.Error):
        exc = exc.__cause__
    if isinstance(exc, sqlite3.Error):
        return (isinstance(exc, (sqlite3.InterfaceError, sqlite3.ProgrammingError))
                and "binding parameter" in str(exc).lower())
    return isinstance(exc, (TypeError, ValueError, AttributeError, OverflowError))


def _remove_replayed(path: Path, session_id: str) -> None:
    """Delete a spool file whose row was just written. If it cannot be deleted, this process never
    replays it again, and replay goes on with the files after it, which are still older than any
    live row. Nothing on disk marks it, so a restart writes the row a second time."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _REPLAYED_UNREMOVABLE.add(path)
        logger.error("Spooled transcript row for %s was written, but %s could not be deleted (%s); "
                     "delete it by hand, or the next start writes that row again", session_id, path, exc)


def _quarantine_spool_file(path: Path, session_id: str, exc: BaseException) -> None:
    """Move a spool file whose row the database rejected out of every replay, so it cannot hold its
    session's later rows back on every write and every restart. It stays on disk for manual recovery."""
    target = path.with_name(path.name + QUARANTINE_SUFFIX)
    try:
        path.replace(target)
    except OSError as move_exc:
        logger.error("Spooled transcript row for %s in %s was rejected by the database (%s) and could "
                     "not be quarantined: %s", session_id, path, exc, move_exc)
        return
    logger.warning("Spooled transcript row for %s was rejected by the database (%s); moved it to %s "
                   "for manual recovery and continuing with the session's later rows",
                   session_id, exc, target)


def _order_flush_files(paths) -> list[Path]:
    """Order recovery payloads by :func:`_spool_sort_key`, as :func:`drain_transcript_spool` does.
    The store restores a conversation by AUTOINCREMENT id and spool files have random names, so
    any other order permanently scrambles the recovered transcript.

    Keeps only the key and path, not decoded payloads; the caller re-reads each file to replay it.
    Unparseable files sort last by name.
    """
    entries = []
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        # OSError: unreadable; ValueError: bad JSON or bytes; RecursionError: nesting too deep.
        except (OSError, ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict):
            entries.append(((0, *_spool_sort_key(payload, path.name)), path))
        else:
            entries.append(((1, 0.0, 0.0, path.name), path))
    entries.sort(key=lambda entry: entry[0])
    return [path for _key, path in entries]


def _resolve_payload_session(session_resolver, source_key, payload: dict[str, Any], session_key: str):
    """``(session_id, persistence)`` for a pending payload, or None to preserve its file.

    The recorded slot key is tried first: when the store knows it, it names the session the event
    was queued for, and re-deriving from a source that no longer carries the receiving bot's
    identity could pick another conversation. Only a confirmed miss (the resolver answers None)
    falls back to the store's key for the recorded ``source``. A failed lookup is not a miss: it
    stops here and keeps the file for the next boot, or a transient read error on the slot key
    would land the message in whichever other conversation the derived key names.
    """
    keys = [session_key]
    source = payload.get("source")
    if callable(source_key) and isinstance(source, dict):
        try:
            keys.append(source_key(source))
        # health: allow BLE001 -- an underivable source still recovers through the recorded key
        except Exception as exc:
            logger.debug("Could not derive the store key for %s: %s", session_key, exc)
    for key in dict.fromkeys(keys):
        if not isinstance(key, str) or not key:
            continue
        try:
            resolved = session_resolver(key, not_after=payload.get("ts"))
        # health: allow BLE001 -- a failing lookup preserves the flush file for the next boot
        except Exception as exc:
            logger.debug("Session key->id resolution failed for %s: %s", key, exc)
            return None
        if not resolved:
            continue
        return resolved if resolved[1] is not None else None
    return None


def recover_pending_to_db(persistence=None, *, session_resolver=None, source_key=None) -> int:
    """Replay flush-dir ``*.json`` files into state.db; return the number of messages recovered.
    See :func:`recover_pending_spool`, which also reports the sessions it held back."""
    return recover_pending_spool(persistence, session_resolver=session_resolver,
                                 source_key=source_key)[0]


def recover_pending_spool(persistence=None, *, session_resolver=None,
                          source_key=None) -> tuple[int, set[str]]:
    """Replay flush-dir ``*.json`` files via ``messages.append``, deleting each on success.

    ``persistence`` is a storage interface handle; ``None`` opens (and afterwards closes) one on the
    current home's store. ``session_resolver`` (optional ``(session_key, not_after=ts) ->
    (session_id, persistence) | None``, as :func:`recover_gateway_pending` builds from the session
    store) is required for real flush files: adapter ``MessageEvent`` objects carry no
    ``session_id``, so without it every recovery lands in the skip branch. A returned handle routes
    the append to the profile store owning the key (multiplexed gateways); ``None`` preserves the
    file. ``source_key`` (optional ``source dict -> session_key``) derives the store's own key from
    a payload's recorded ``source``; it is tried when the recorded slot key, which follows the
    queuing adapter's isolation flags, names no session the store knows (#136189).
    Returns ``(recovered, held_back)``: the number of
    messages recovered, and the session ids whose spool files this pass held back after a failed
    replay, so the live writer can drain them before that session's next row.
    """
    flush_files = _order_flush_files(_get_flush_dir().glob("*.json"))
    if not flush_files:
        return 0, set()
    own_store = persistence is None
    if own_store:
        from persistence_assembly import open_persistence, profile_scope
        persistence = open_persistence(profile_scope(), eager=True)
    recovered = 0
    # Sessions whose spool replay already failed this pass -> files held back for them. Ordering is a
    # per-session property, so one unhealthy session must not hold back the others.
    blocked_sessions: dict[str, int] = {}
    try:
        for path in flush_files:
            if path in _REPLAYED_UNREMOVABLE:
                continue
            # One unparseable payload or rejected append must only skip THIS file: the file is
            # never unlinked, so aborting the pass would re-poison every later boot.
            try:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                # Agent-history snapshots use a different schema (reason +
                # messages list) and are meant for manual operator recovery,
                # not automatic DB insertion. Skip them silently.
                if payload.get("reason") == AGENT_HISTORY_REASON:
                    continue
                if _recover_one_payload(persistence, path, payload,
                                        session_resolver=session_resolver, source_key=source_key,
                                        blocked_sessions=blocked_sessions):
                    recovered += 1
                    _remove_replayed(path, payload.get("session_key", ""))
            # health: allow BLE001 -- per-file boundary moved unchanged from recover_pending_to_db; a traceback per locked-DB file would only add noise
            except Exception as exc:
                logger.warning("Failed to recover pending message from %s: %s", path, exc)
    finally:
        if own_store:  # shutdown cancellation/interrupt must not strand an owned store
            with contextlib.suppress(Exception):
                persistence.close()
    if recovered:
        logger.info("Recovered %d pending message(s) from shutdown flush", recovered)
    if blocked_sessions:
        # Otherwise a spool dir that never empties gives an operator no reason why.
        logger.info("Held back %d spooled transcript file(s) for the next start after a failed replay: %s",
                    sum(blocked_sessions.values()),
                    ", ".join(f"{sid} ({count})" for sid, count in blocked_sessions.items()))
    return recovered, set(blocked_sessions)


def _recover_one_payload(persistence, path: Path, payload: dict[str, Any], *,
                         session_resolver=None, source_key=None,
                         blocked_sessions: dict[str, int]) -> bool:
    """Append one flush payload through ``persistence``; False when it was not replayed (the file is
    kept, or quarantined when the database rejected the row itself)."""
    from persistence.conversation.messages import NewMessage
    # Cap-dropped transcript payloads carry the full message dict keyed by session_id: replay it
    # directly (#78182). This handles spool files that were never drained before a restart.
    if payload.get("reason") == TRANSCRIPT_CAP_DROP_REASON:
        from gateway.session_transcript import transcript_append_kwargs, write_transcript_row
        data = payload.get("data", {}) or {}
        spooled_sid, message = data.get("session_id", ""), data.get("message")
        if not spooled_sid or not isinstance(message, dict):
            logger.warning("Cannot recover structurally invalid transcript spool "
                           "file %s; preserved for manual inspection", path)
            return False
        if spooled_sid in blocked_sessions:
            # An older message for this session could not be replayed. Writing this one now would give
            # it a lower row id than the message it follows, permanently inverting the transcript, so
            # leave it for the next start.
            blocked_sessions[spooled_sid] += 1
            return False
        try:
            fields = transcript_append_kwargs(spooled_sid, message, fallback_ts=payload.get("ts"))
            del fields["session_id"]
            write_transcript_row(persistence, spooled_sid, message,
                                 lambda session_id, _message: persistence.messages.append(session_id, NewMessage(**fields)))
        except Exception as exc:
            if is_row_rejection(exc):  # no retry can write it, so it must not hold the session back
                _quarantine_spool_file(path, spooled_sid, exc)
                return False
            # Same contract as drain_transcript_spool: stop this session's replay on the first failure
            # and keep the remaining spool files for the next attempt.
            blocked_sessions[spooled_sid] = 1
            raise
        return True
    from gateway.inbound_record import row_content
    session_key, data = payload.get("session_key", ""), payload.get("data", {})
    text = data.get("text", "")
    if not text or not session_key:
        logger.warning("Cannot recover structurally invalid pending message from %s; "
                       "the flush file has been preserved", path)
        return False
    # session_key is a gateway routing key (e.g. "agent:main:telegram:..."); appending a row
    # needs the real session_id, which real payloads lack — the resolver supplies it together with
    # the store owning the key. ``persistence`` (the owned default) serves only payloads that already
    # carry a session_id; a resolver-resolved payload goes to the resolver's handle alone, never the
    # ambient root store (a None handle from the resolver is not a fallback signal; it is "preserve").
    session_id, target = data.get("session_id", ""), persistence
    if not session_id and session_resolver is not None:
        resolved = _resolve_payload_session(session_resolver, source_key, payload, session_key)
        if resolved:
            session_id, target = resolved
    if not session_id:
        logger.warning("Cannot recover pending message for %s: no session_id in flush file and "
                       "session_key-to-id resolution failed. "
                       "The message text is preserved in %s", session_key, path)
        return False
    # No turn runs for it: a chat on a pool computer, which never sees this row, is owed a line of it.
    owner = _owned_by(getattr(getattr(target, "scope", None), "profile_dir", None))   # the row's store, not the spool's
    host_pin.append_outside_a_turn(target, session_id, NewMessage(role="user", content=row_content(text, owner),
                                                                  timestamp=payload.get("ts", int(time.time()))))
    return True


def recover_gateway_pending(runner) -> int:
    """Replay every ``pending_messages`` spool this gateway owns into state.db; return the count.

    ``_get_flush_dir`` follows the active HERMES_HOME, so a routed turn on a multiplexed gateway spools
    its stalled transcript backlog under ``profiles/<name>/`` and the runtime drain forgets it on
    restart. After the launch home, replay each served profile inside its own home so the default
    store ``recover_pending_spool`` opens is that profile's state.db (#123584). The sessions a pass
    holds back are marked on the session store, so their next live row drains the spool first.
    """
    from gateway.run import _multiplex_profile_homes
    from gateway.session import SessionSource
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    store = runner.session_store

    def resolve(session_key, *, not_after=None):
        # The id the session store resolves, with the handle beside the store owning the key.
        resolved = store.resolve_session_id_for_key(session_key, not_after=not_after)
        return (resolved[0], store._persistence_for_key(session_key)) if resolved else None

    def source_key(source):
        # The store's own key for the queued event's source, whatever the adapter keyed it by.
        return store._generate_session_key(SessionSource.from_dict(source))

    recovered, held_back = recover_pending_spool(session_resolver=resolve, source_key=source_key)
    store.mark_spooled_drop_sessions(held_back)
    if not getattr(runner.config, "multiplex_profiles", False):
        return recovered
    launch_home = Path(get_hermes_home()).resolve()
    for name, home in _multiplex_profile_homes(runner.config):
        if Path(home).resolve() == launch_home or not (Path(home) / "pending_messages").is_dir():
            continue
        token = set_hermes_home_override(str(home))
        try:
            count, held_back = recover_pending_spool(session_resolver=resolve, source_key=source_key)
        except Exception:  # one profile's unreadable spool must not strand the others'
            logger.warning("Pending-message recovery failed for profile %s", name, exc_info=True)
            continue
        finally:
            reset_hermes_home_override(token)
        recovered += count
        store.mark_spooled_drop_sessions(held_back)
    return recovered


def flush_agent_history_to_file(session_id: Optional[str], history: list) -> None:
    """Best-effort dump of an agent's in-memory transcript before teardown. Used when
    ``_flush_messages_to_session_db`` raises (e.g. FTS/SQLite corruption): the transcript is written
    outside the broken DB so an operator can salvage it after repairing state.db. Failures are
    swallowed — shutdown must never block on a best-effort backup."""
    if not history:
        return
    try:
        flush_dir = _get_flush_dir()
        snapshot = []
        for _m in history:
            try:
                plain = isinstance(_m, (dict, list, str, int, float, bool, type(None)))
                snapshot.append(_m if plain else str(_m))
            except Exception:
                continue
        _write_payload(flush_dir, {
            "reason": AGENT_HISTORY_REASON, "issue": "#72680",
            "session_id": session_id, "count": len(snapshot), "messages": snapshot,
        })
        logger.warning("Preserved %d in-memory message(s) for session %s "
                       "(possible FTS corruption — recover after repairing state.db)",
                       len(snapshot), session_id)
    except Exception as _e:
        logger.warning("Agent-history shutdown preservation failed for session %s: %s", session_id,
                       _e)
