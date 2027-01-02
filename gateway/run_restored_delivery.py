"""Candidate selection for resumed sessions, including Relay fronted platforms."""
import logging
from typing import Any, Optional

from gateway.config import Platform

logger = logging.getLogger("gateway.run")


def resume_pending_candidates(runner: Any, platform: Optional[Platform] = None) -> Optional[list]:
    """Snapshot pending entries unless enumeration fails or the boot loop breaker owns the break.

    Fork: a session that is otherwise resumable but whose ``resume_reason`` is NOT recognized is the
    founding-bug signature (silently dropped from startup auto-resume, never wakes on its own), so it is
    warned about; structural deferral (suspended, no origin) stays silent."""
    from gateway.run import _auto_resume_max_attempts, _restart_loop_threshold
    # Resume-request DROPBOX: external tools (the safe-restart watcher) ask for a resume via atomic
    # request files instead of editing sessions.json (last-writer-wins clobber race). Consumed BEFORE
    # the snapshot so a request flows through the same gates as a gateway-marked session. Fail-open: a
    # broken dropbox never blocks resume of gateway-marked sessions.
    runner._sweep_resume_requests()
    relay = runner._primary_adapters().get(Platform.RELAY) if platform == Platform.RELAY else None
    fronts = getattr(relay, "fronts_platform", None)
    try:
        runner.session_store._ensure_loaded()
        from gateway.delivery_ledger import ledger_enabled, pending_resume_sessions
        from gateway.session_lifecycle import reply_answers_cut_turn
        # A saved reply still owed for the interrupted turn means that turn was answered: recovery
        # delivers it, and a resume here would generate a second one. An earlier turn's reply holds nothing.
        owed = pending_resume_sessions() if ledger_enabled() else {}
        with runner.session_store._lock:
            pending = [
                entry for entry in runner.session_store._entries.values()
                if entry.resume_pending
                and not entry.suspended
                and entry.origin is not None
                and (platform is None or entry.origin.platform == platform
                     or (callable(fronts) and fronts(entry.origin.platform)))
                and not (entry.session_key in owed and reply_answers_cut_turn(entry, owed[entry.session_key]))
            ]
            candidates = [entry for entry in pending if entry.resume_reason in runner._AUTO_RESUME_REASONS]
            unknown = [(entry.session_key, entry.resume_reason) for entry in pending
                       if entry.resume_reason not in runner._AUTO_RESUME_REASONS]
    except Exception as exc:
        logger.warning("Failed to enumerate resume-pending sessions: %s", exc, exc_info=True)
        return None
    for key, reason in unknown:
        logger.warning(
            "Auto-resume skipped session %s: resume_reason %r is not in _AUTO_RESUME_REASONS %s — the "
            "session stays resume_pending and will only resume on the next inbound message (not at "
            "startup).", key, reason, sorted(runner._AUTO_RESUME_REASONS))
    # Only boots with interrupted sessions count; a tripped boot still serves inbound. One process
    # is one boot: adapter reconnects and later platforms reuse its verdict instead of each
    # recording another boot and tripping the breaker on themselves.
    if candidates:
        tripped = runner.__dict__.get("_restart_loop_tripped")
        if tripped is None:
            try:
                from gateway import restart_loop_guard as guard
                max_restarts, window, max_gap = runner._restart_loop_guard_config()
                tripped = guard.check_and_record(max_restarts, window, max_gap_seconds=max_gap)
            except Exception as exc:
                logger.debug("Restart-loop guard check skipped: %s", exc, exc_info=True)
                tripped = False
            runner._restart_loop_tripped = tripped
        if tripped:
            # Fork: the per-session F2 replay-mark -> SUSPEND breaker is the PRIMARY mechanism (it suspends
            # the ONE looping session while healthy ones still resume); this global guard only
            # short-circuits when F2 cannot act, and the log names which mechanism owns the break
            # (``deferred_to``) so an operator can tell a working breaker from a broken one.
            f2_armed = _restart_loop_threshold() > 0
            logger.warning(
                "Restart-loop guard tripped at boot: deferred_to=%s (per-session replay breaker "
                "threshold=%s, per-session auto-resume cap=%s). Auto-resume proceeds for sessions "
                "that are still under both per-session limits.",
                "per_session_breaker" if f2_armed else "global_guard",
                _restart_loop_threshold(), _auto_resume_max_attempts())
            if not f2_armed:
                return None
    return candidates


def resumable(runner: Any, entry: Any, window: float, *, recheck: bool = False) -> Optional[tuple]:
    """``(source, adapter)`` when *entry* may be auto-resumed now, else ``None``. *recheck*: a deferred
    pass re-reads the live entry first, since a turn may have answered (or a /new replaced) it meanwhile."""
    from gateway.run import _is_fresh_gateway_interruption
    from gateway.session_authorities import all_authorities, holds_admission
    if recheck:
        live = runner.session_store.lookup_by_session_key(entry.session_key)
        if live is None or live.session_id != entry.session_id or not live.resume_pending or live.suspended:
            return None
    # Canonical admissions own restart decisions, including unknown pauses: legacy synthetic resume must
    # not race their restored FIFO.
    if any(holds_admission(authority, entry.session_id) for authority in all_authorities(runner)):
        return None
    # Epoch math: the marker was stamped naive-local by the previous process, possibly on the other side
    # of a DST change; wall-clock subtraction is off by the shift.
    if not _is_fresh_gateway_interruption(entry.last_resume_marked_at or entry.updated_at, window_secs=window):
        return None
    if runner._is_session_running(entry.session_key):  # no second turn
        logger.info("Auto-resume not scheduled for %s: a turn is already running, started by a replayed or new "
                    "message", entry.session_key)
        return None
    source = runner._restored_source(entry)
    adapter = runner._delivery_adapter_for(source)
    if adapter is None:
        logger.debug("Skipping auto-resume for %s: adapter not ready for %s", entry.session_key,
                     getattr(source.platform, "value", source.platform))
        return None
    return source, adapter


def resume_interruption_token(entry: Any) -> tuple:
    """Identity of one restart interruption: scheduling claims it, dispatch re-checks it.
    Binds to the route entry's creation stamp (not ``session_id``) so compression rotation during
    a failed resume does not mint a fresh claim and replay on reconnect."""
    created = getattr(entry, "created_at", None)
    conv = created.isoformat() if created else entry.session_id
    return conv, entry.last_resume_marked_at or entry.updated_at


def startup_resume_superseded(runner: Any, event: Any, session_key: str) -> bool:
    """True when a scheduled startup resume is no longer current (scheduling and dispatch are
    separate event-loop turns): the entry left ``resume_pending``, was suspended or replaced, a
    canonical admission or queued human message superseded it, or the slot no longer holds our
    specific pending claim."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    from gateway.session_authorities import all_authorities, holds_admission
    meta = event.metadata or {}
    token = meta.get("resume_interruption")
    if token is None:
        return False
    expected_sid = meta.get("resume_session_id")
    claim_ts = meta.get("resume_claim_ts")
    store = runner.session_store
    with store._lock:
        entry = store._entries.get(session_key)
        current = resume_interruption_token(entry) if entry is not None else None
        same_sid = expected_sid is None or (entry is not None and entry.session_id == expected_sid)
        valid = bool(entry and entry.resume_pending and not entry.suspended and same_sid)
    admitted = bool(entry) and any(holds_admission(a, entry.session_id) for a in all_authorities(runner))
    auth_check = getattr(runner, "_is_user_authorized_for_source", None)
    human_waiting = any(
        not queued.internal
        and runner._session_key_for_source(queued.source) == session_key
        and (not callable(auth_check) or auth_check(queued.source))
        for queued in getattr(runner, "_startup_restore_queue", ())
    )
    state = runner._peek_session_state(session_key)
    ours = (
        bool(state)
        and state.turn.agent is _AGENT_PENDING_SENTINEL
        and (claim_ts is None or state.turn.started_ts == claim_ts)
    )
    if valid and current == token and not admitted and not human_waiting and ours:
        return False
    logger.info(
        "Skipping superseded startup resume for %s (valid=%s same_interruption=%s admitted=%s "
        "human_waiting=%s slot_ours=%s)", session_key, valid, current == token, admitted, human_waiting, ours,
    )
    return True
