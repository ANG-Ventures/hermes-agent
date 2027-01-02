"""SessionStore explicit suspension, crash-recovery markers, pruning and shared clock/id helpers."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, UTC
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from gateway.session_persistence import _apply_to_held_row, _held_row_entry
from gateway.session_routing_state import RESUME_RESET, SessionStoreHost, _yolo_choice
from persistence.conversation.sessions import parse_model_config
from persistence.core.errors import STORE_FAILURES
from session_rules.session_ids import new_session_id
from hermes_constants import get_hermes_home

if TYPE_CHECKING:
    from gateway.session import SessionEntry, SessionSource

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.session")


def _now() -> datetime:
    """Return the current local time."""
    return datetime.now()


def _new_session_id(now: datetime) -> str:
    return new_session_id(now, hex_len=8)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse_iso(value) -> Optional[datetime]:
    """``datetime.fromisoformat`` that returns None for empty/malformed input."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


# Auto-continue freshness window (1 hour) after the ``resume_pending`` mark; ``gateway/run.py``
# bridges config.yaml ``agent.gateway_auto_continue_freshness`` into the env var at startup.
_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT = 60 * 60


# Set on a delegate subagent's row a user explicitly switched a chat onto (``/resume <child> --all``,
# handoff). ``_delegate_from`` stays: it is lineage (compression continuations, the running worker's
# publish check), not a routing flag; this marker alone tells the route guard the user chose the row.
CHAT_ADOPTED_MARKER = "_chat_adopted"


def is_delegate_child_row(row: dict) -> bool:
    """A subagent's row no chat owns: never a chat's route or topic-binding target, and an explicit switch
    onto one adopts it. Marked by ``_delegate_from``, or created by a subagent (``created_source`` survives
    the peer stamp that relabels ``source``). A ``chat_owned`` row stays routable (peer recovery's
    ``_DELEGATE_CHILD_EXCLUSION_SQL`` applies the same rule, except to a ``false`` / ``null`` marker)."""
    config = parse_model_config(row.get("model_config"))
    created = row.get("created_source")
    # Fork (t_b9d81184): a chat's own session that only inherited the marker (gateway recovery made it) stays a human route.
    inherited = created not in (None, "", "subagent") and bool(row.get("session_key"))
    return ((bool(config.get("_delegate_from")) and not inherited) or created == "subagent") and not chat_owned(config)


def crash_turn_max_age() -> int:
    """Oldest crash-left turn marker recovery still re-arms (older ones are cleared, never
    resumed); the stuck-loop counter uses the same bound so it counts only turns that replay."""
    try:
        timeout = float(os.environ.get("HERMES_AGENT_TIMEOUT") or 1800)
    except ValueError:
        timeout = 1800.0
    return max(60 * 60, int(max(1.0, timeout) * 2))


def _is_live_turn_marker(entry: SessionEntry, epoch_now: float, max_age_seconds: int) -> bool:
    """A turn marker the dead process left on a non-suspended session, recent enough to resume."""
    started_at = entry.active_turn_started_at
    if not entry.active_turn_token or started_at is None or entry.suspended:
        return False
    if entry.user_stopped_at is not None:
        # The user killed this turn on purpose; a crash marker left behind by the same stop must
        # not revive it.
        return False
    # Epoch arithmetic: a pre-upgrade naive marker reads as local time, an aware one exactly.
    return max_age_seconds <= 0 or epoch_now - started_at.timestamp() <= max_age_seconds


def chat_owned(config: dict) -> bool:
    """A /new continuation, or a row the user switched a chat onto: the chat's own conversation."""
    return "_reset_from" in config or bool(config.get(CHAT_ADOPTED_MARKER))


def auto_continue_freshness_window() -> float:
    """Resume-scheduler freshness window; stale automation never discards the transcript."""
    raw = os.environ.get("HERMES_AUTO_CONTINUE_FRESHNESS")
    try:
        return float(raw) if raw else float(_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT)
    except (TypeError, ValueError):
        return float(_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT)


# A cut turn older than this is not told to its chat any more. A ledger row lives as long.
UNANSWERED_NOTICE_WITHIN_S = 24 * 60 * 60
# The metadata of a chat whose suspended conversations were replaced before their notices were stored: what each
# ``CutTurn`` holds.
UNANSWERED_KEY = "unanswered_cut_turns"


@dataclass(frozen=True)
class CutTurn:
    """A turn that was cut and will not run again, whose sender has not been told yet."""

    session_id: str
    marked_at: float
    replaced: bool = False  # a newer conversation has the chat
    origin: Optional[SessionSource] = None  # of a replaced one: who wrote there, and through which bot
    transport_profile: Optional[str] = None

    @property
    def expired(self) -> bool:
        return time.time() - self.marked_at > UNANSWERED_NOTICE_WITHIN_S


def untold_cut_turns(entry: SessionEntry) -> list[CutTurn]:
    """The cut turns this chat still has to be told about (``stuck_loop_counts.tell_unanswered``): the one a breaker
    suspended it in while it was marked to resume, and those of suspended conversations new messages replaced."""
    from gateway.session import SessionSource
    found = [CutTurn(str(kept["session_id"]), kept["marked_at"], True, SessionSource.from_dict(kept["origin"]),
                     kept["transport_profile"])
             for kept in entry.metadata.get(UNANSWERED_KEY) or ()]
    marked_at = entry.last_resume_marked_at
    if entry.suspended and entry.resume_pending and entry.user_stopped_at is None and marked_at is not None:
        found.append(CutTurn(entry.session_id, marked_at.timestamp(), False, entry.origin, entry.transport_profile))
    return found


def kept_for_successor(ended: SessionEntry) -> dict[str, Any]:
    """The metadata with which the conversation that replaces *ended* still owes the notice."""
    from gateway.bot_peer_notices import automatic_notices_allowed  # a bot gets none, and ``to_dict`` forgets it is one
    untold = [{"session_id": turn.session_id, "marked_at": turn.marked_at, "origin": turn.origin.to_dict(),
               "transport_profile": turn.transport_profile}
              for turn in untold_cut_turns(ended)
              if turn.origin is not None and automatic_notices_allowed(turn.origin) and not turn.expired]
    return {UNANSWERED_KEY: untold} if untold else {}


def _reset_resume(entry: SessionEntry) -> None:
    for field, value in RESUME_RESET.items():
        setattr(entry, field, value)


def stamp_cut_turn(entry: SessionEntry, turn_started_at: Optional[datetime] = None) -> None:
    """Record on a resume mark when the turn it stands for started: the latest of the caller's
    clock, the turn marker's (an in-band follow-up runs on its opener's marker) and the start already
    recorded (a re-mark never moves it back; ``RESUME_RESET`` clears it with the mark)."""
    known = [at for at in (turn_started_at, entry.active_turn_started_at, entry.resume_turn_started_at)
             if at is not None]
    if known:
        entry.resume_turn_started_at = max(known, key=datetime.timestamp)


def reply_answers_cut_turn(entry: SessionEntry, reply_created_at: float) -> bool:
    """Whether a delivery-ledger reply created at *reply_created_at* (epoch) is the answer of the turn
    the resume mark stands for. An earlier turn's reply predates that turn's start. Without a recorded
    start only a reply newer than the mark counts, so an unmatched one leaves the turn to resume."""
    start = entry.resume_turn_started_at or entry.last_resume_marked_at
    return start is not None and reply_created_at >= start.timestamp()


@dataclass(frozen=True)
class StopDurableTarget:
    """Pre-await ownership snapshot for atomic user-stop durable marker cleanup."""

    session_key: str
    session_id: str
    expected_token: Optional[str]
    clear_resume: bool
    expected_resume_marked_at: Optional[datetime]


class SessionLifecycleMixin(SessionStoreHost):
    """SessionStore explicit boundaries and crash-recovery markers."""

    if TYPE_CHECKING:  # SessionPersistenceMixin's
        @property
        def _routing_file_is_only_copy(self) -> bool: ...

    def routes_unread(self) -> bool:
        """state.db's routing index was not read yet, so a key that is missing here may still be a chat."""
        with self._lock:
            return self._state.awaits_db_reconcile and not self._routing_file_is_only_copy

    def routing_index_path(self) -> Path:
        """The state.db that has the routing index, for a message about it."""
        return Path(getattr(self, "_routing_home", None) or get_hermes_home()) / "state.db"

    def _is_session_ended_in_db(self, session_id: str, session_key: Optional[str] = None) -> bool:
        """True iff state.db says the session is gone: ended (non-null end_reason), hard-deleted
        (no row in a readable owning DB), or a delegate subagent's row (never a chat's route). No DB or a DB error -> False (same failure mode as
        ``_prune_stale_sessions_locked``). Lets routing self-heal a session finalized or deleted
        while the gateway stays alive. Store resolved from the owning profile.

        Used by ``get_or_create_session`` to self-heal at routing time: ``_prune_stale_sessions_locked``
        only runs at startup, so a session ended in the DB while the gateway stays alive (any path that
        finalizes the row without clearing sessions.json) would otherwise be reused as a live routing key
        and silently swallow every subsequent message until the next restart (#54878 — the live-gateway
        variant of #52804/FM9). A hard delete is the same shape one step further: the row is GONE, not
        merely ended, and reusing the route makes run_agent's INSERT OR IGNORE resurrect the deleted
        session with its old id (#42422) — so a missing row is treated exactly like an ended one. DB
        errors are non-fatal — never block routing on a failed lookup.
        The store is resolved from the row's owning profile rather than the ambient scope: an unscoped
        background writer keeps its own copy of the same session, and comparing against that copy reports a
        live session as ended (#66887).

        Pass *session_key* when the owning key is known but the id may have left the routing index:
        after the self-heal re-homes the key, the id has no owner and would resolve to the launch
        store, which never holds a routed profile's rows (#118862).
        """
        with self._lock:
            if session_id in self._rows_pending:
                # A route transition published this id and has not inserted/reopened its row yet
                # (a /new racing a turn that resolves the route as it finishes): healing it here
                # would hand the route back to the conversation the user just left.
                return False
        answered, row = self._owned_row(session_id, session_key)
        if not answered:
            return False
        # A delegate subagent's row is never a chat's conversation: a route left naming one (written while
        # the subagent captured the thread, #138210) is stale, so recovery hands the chat back to its owner.
        return row is None or row.end_reason is not None or is_delegate_child_row(row.as_session_row())

    def _is_delegate_child_in_db(self, session_id: str, session_key: Optional[str] = None) -> bool:
        """True when *session_id*'s row exists and is a subagent's row no chat owns (``is_delegate_child_row``).
        No DB, a DB error or a missing row -> False."""
        answered, row = self._owned_row(session_id, session_key)
        return answered and row is not None and is_delegate_child_row(row.as_session_row())

    def _owned_row(self, session_id: str, session_key: Optional[str]):
        """``(True, row)`` once the owning profile's store answered (``row`` None = hard-deleted), else
        ``(False, None)`` (no store, no id, or a DB error)."""
        store = self._persistence_for_key(session_key) if session_key else self._persistence_for_session_id(session_id)
        if not store or not session_id:
            return False, None
        try:
            return True, store.sessions.get(session_id)
        except Exception:  # never block routing on a failed lookup
            logger.debug("Route row lookup failed for %s", session_id, exc_info=True)
            return False, None

    def _local_receipt_target(self, entry: Optional[SessionEntry]) -> Optional[str]:
        """The physical target the authority's receipt names for *entry*'s local route, else None
        (not a local route, no receipt, or the receipt belongs to another route).

        Such a route moves only through the authority (compression and reset advance the receipt
        and the route in one transaction), and its first admitted turn reopens a stamped row
        (``reopen_local_session``). A row stamped ended (a viewer's ``ws_orphan_reap``) is
        therefore never a stale route: dropping it minted a replacement id the authority refuses
        (``admission_conflict``) and stranded the conversation (#140642)."""
        origin = getattr(entry, "origin", None)
        if origin is None or getattr(origin, "platform", None) is None or origin.platform.value != "local":
            return None
        store = self._persistence_for_key(entry.session_key)
        if store is None:
            return None
        from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
        try:
            receipt = store.bindings.receipt(str(origin.chat_id))
            if receipt.route != entry.session_key:
                return None
            return str(receipt.entry["session_id"]) or None
        except (AuthorityRefusal, *STORE_FAILURES, KeyError, TypeError, AttributeError):
            return None

    def _api_bound(self, entry: Optional[SessionEntry]) -> bool:
        """*entry*'s API route is the one its binding receipt names (``bind_api_session``). Like a
        local receipt route it moves only through the authority, and its next admitted turn reopens a
        stamped row (``reopen_api_session``): replacing it forked the caller's conversation onto a
        minted id every later run on it refused (``admission_conflict``)."""
        origin = getattr(entry, "origin", None)
        if origin is None or getattr(origin, "platform", None) is None or origin.platform.value != "api_server":
            return False
        store = self._persistence_for_key(entry.session_key)
        if store is None:
            return False
        try:
            binding = store.bindings.api_binding(str(origin.chat_id))
            return binding is not None and binding.entry["session_key"] == entry.session_key
        except (*STORE_FAILURES, ValueError, KeyError, TypeError):
            return False

    def _route_reset_reason(self, entry: SessionEntry) -> Optional[str]:
        """Only explicit suspension replaces a routed conversation; time never does."""
        return "suspended" if entry.suspended else None

    def _update_entry(self, session_key: str, mutate) -> bool:
        """Apply ``mutate(entry)`` under ``_lock`` and full-save outside ``_lock``; False when the
        entry is missing or *mutate* returned False (nothing to persist)."""
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None or mutate(entry) is False:
                return False
            save = None if self._state.awaits_db_reconcile else self._routing_save_locked()
        if save is None:
            # Reconcile a recovered state.db off-lock first, so the full write keeps DB-only routes.
            self._ensure_loaded()
            with self._lock:
                save = self._routing_save_locked()
        self._persist_routing_data(*save)
        return True

    def set_session_yolo(self, session_key: str, enabled: Optional[bool]) -> bool:
        """Persist the lane's ``/yolo`` bypass (None: back to the launch policy). True when that is stored: for an OFF or
        None also when nothing stored says ON, or when only the records have it (``yolo_grants``): the one its route
        names is gone, or the OFF is noted, which the next load that can read state.db applies. False when it is not: an
        ON of a key with no entry, or an OFF that may not reach the stored ON it is meant for. Raises when nothing durable
        took it. A failed ON is OFF then."""
        said_off = self._state.said_off
        try:
            stored = self._store_session_yolo(session_key, enabled)
        except Exception:
            said_off[session_key] = False
            raise
        if enabled:
            said_off.pop(session_key, None)
        else:
            said_off[session_key] = stored
        return stored

    def _store_session_yolo(self, session_key: str, enabled: Optional[bool]) -> bool:
        grants = self._yolo_grants
        try:
            self._ensure_loaded()
        except Exception:  # a start's own repair of the index could not be saved: that must not keep an OFF from being noted
            if enabled or not self._loaded:
                raise
        with self._lock:
            held = entry.yolo_grant if (entry := self._entries.get(session_key)) is not None else None
            doubt = self._doubts_yolo_locked(session_key)
        if enabled and entry is None:
            return False
        # Read before the OFF: state.db's row may be ON though the route here is off.
        stale = not enabled and self._routing_persistence is not None and self._stored_yolo_is_on(session_key)
        given: Optional[str] = None
        revoked = not enabled and grants.revoke(session_key, held, note=doubt)

        def _apply(entry: SessionEntry):
            # A restart needs it in the file; and a row may be ON that reads as off only for want of its record.
            changed = (enabled or entry.yolo is not enabled or self._state.awaits_db_reconcile or stale
                       or grants.doubted())
            entry.yolo = enabled  # set even when equal: after an outage start this is the user's word, not the file's
            entry.yolo_grant = given
            return bool(changed)
        try:
            if enabled:
                given = grants.give(session_key, note=doubt)
            saved = self._update_entry(session_key, _apply)
        except Exception as exc:
            if revoked:
                logger.warning("gateway.session: /yolo is off for %s, but its route was not saved: %s",
                               session_key, exc, exc_info=True)
            grants.revoke(session_key, held, given, note=True)  # state.db still has the ON: also should its record come back
            with self._lock:
                if (entry := self._entries.get(session_key)) is not None and entry.yolo and entry.yolo_grant in (held, given):
                    entry.yolo = False
            if revoked:
                return True
            raise
        if not enabled:
            # Without a record gone or a note, one that only sessions.json took would go with that file.
            in_store = self._routing_file_is_only_copy or self.yolo_on_is_stored()
            if enabled is None and in_store and not doubt and entry is not None:
                grants.forget_notes(session_key)
            return revoked or ((saved or not doubt) and in_store)
        grants.revoke(session_key, held, keep=given if saved else None)  # not saved: the route went meanwhile
        grants.not_taken(given)
        return saved

    def yolo_on_is_stored(self) -> bool:
        """Whether an ON just set outlives a restart: one that only sessions.json has reads as OFF there."""
        state = self._state
        return (self._routing_persistence is not None
                and not state.awaits_db_reconcile and not state.routing_db_sync_pending and not state.file_unread)

    def yolo_off_doubt(self, session_key: str) -> str:
        """Why a chat whose /yolo reads as off may be ON again without a word of the owner: ``unread`` (its stored choice
        could not be looked up), ``unsaved`` (its last OFF or /new was not stored), or "" when it will not."""
        self._ensure_loaded()
        grants, state = self._yolo_grants, self._state
        said = state.said_off.get(session_key)
        if said or grants.noted(session_key):
            return ""
        with self._lock:
            entry, pending = self._entries.get(session_key), state.routing_db_sync_pending
            waits = state.awaits_db_reconcile and not self._routing_file_is_only_copy
            unread = waits or (entry is None and self._doubts_yolo_locked(session_key))
        if not unread and entry is not None and (pending or grants.doubted()):
            unread = self._stored_yolo_is_on(session_key)
        if said is False and (unread or pending):
            return "unsaved"
        return "unread" if unread else ""

    def _stored_yolo_is_on(self, session_key: str) -> bool:
        """Whether state.db's own row of the route is ON; also when that cannot be read."""
        try:
            raw = self._routing_persistence.routing.routes_of_key(session_key).get(self._routing_scope())
            return raw is not None and bool(_yolo_choice(json.loads(raw)))
        except (*STORE_FAILURES, OSError, ValueError):
            return True

    def _update_entry_metadata(self, session_key: str, mutate) -> bool:
        """``_update_entry`` that saves only the key's current row after releasing ``_lock``, as
        ``update_session`` does; that row save leaves the sessions.json mirror as it was, while its
        full-rewrite fallback (no state.db, failed upsert) can refresh it. A failed save raises. If a
        reset replaced the entry before the save, the replacement's row is saved; if the key is
        gone, nothing is."""
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None or mutate(entry) is False:
                return False
        self._save_entry(session_key)
        return True

    def _update_all_entries_locked(self, mutate) -> int:
        """Apply ``mutate(entry) -> bool`` to every entry under ``_lock``; save once, after
        releasing it, if any returned True. Returns the count that did."""
        self._ensure_loaded()
        with self._lock:
            changed = sum(1 for entry in self._entries.values() if mutate(entry))
            held = self._unparsed_routes
            for key, data in list(held.items()):  # a held row gets the verdict now, on disk too
                updated = _apply_to_held_row(data, mutate)
                if updated is not None:
                    held[key], changed = updated, changed + 1
            save = self._routing_save_locked() if changed else None
        if save is not None:
            self._persist_routing_data(*save)
            self._ensure_loaded()  # a fallback-only load reconciles now: state.db takes the verdict too
        return changed

    def suspend_session(self, session_key: str) -> bool:
        """Mark a session suspended so it auto-resets on next access (/stop). True if it existed.

        Used by ``/stop`` to prevent stuck sessions from being resumed after a gateway restart (#7536).
        """
        return self._update_entry(session_key, lambda e: setattr(e, "suspended", True))

    def _persist_turn_marker(
        self, session_key: str, token: Optional[str], started_at: Optional[datetime],
        *, expected_token: Optional[str] = None,
        expected_session_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Persist the active-turn pair outside ``_lock`` BEFORE publishing it in memory.
        ``cancel_event`` is checked in ``_prepare``; if a prior attempt already wrote a candidate
        before a retry aborted, ``_persist_entry_candidate`` reconciles SQLite to memory before
        returning False, and once published, ``mark_turn_active`` compensates if cancelled."""
        def _prepare(entry: SessionEntry):
            if cancel_event is not None and cancel_event.is_set():
                return ("abort", None, None)
            if expected_session_id is not None and entry.session_id != expected_session_id:
                return ("abort", None, None)
            if expected_token is not None and entry.active_turn_token != expected_token:
                return ("abort", None, None)
            candidate = entry.to_dict()
            candidate["active_turn_token"] = token
            candidate["active_turn_started_at"] = _iso(started_at)
            touched = _now() if started_at is not None else None
            if touched is not None:
                # Keeps the legacy 120s startup heuristic working for an older binary during a
                # rolling downgrade/upgrade window.
                candidate["updated_at"] = touched.isoformat()
            return ("write", candidate, touched)

        def _publish(current: SessionEntry, touched: Optional[datetime]) -> bool:
            if expected_session_id is not None and current.session_id != expected_session_id:
                return False
            if expected_token is not None and current.active_turn_token != expected_token:
                return False
            current.active_turn_token = token
            current.active_turn_started_at = started_at
            if touched is not None:
                current.updated_at = touched
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

    def mark_turn_active(
        self, session_key: str, *, token: Optional[str] = None,
        expected_session_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Persist exact ownership of the running agent turn; returns the opaque token for
        :meth:`clear_turn_active`. Re-marking replaces the previous token so a stale asynchronous
        unwind cannot clear a newer turn."""
        token = token or uuid.uuid4().hex
        # Aware UTC, unlike the local wall clock elsewhere: the next process compares it with
        # epoch transcript timestamps and may run in another zone (DST, container vs unit TZ).
        ok = self._persist_turn_marker(
            session_key, token, datetime.now(UTC),
            expected_session_id=expected_session_id, cancel_event=cancel_event,
        )
        if not ok:
            return None
        # Cancellation arrived while the durable write was in flight: compensate durably now that
        # memory mirrors disk, so no invisible active-turn marker survives a crash.
        if cancel_event is not None and cancel_event.is_set():
            self.clear_turn_active(session_key, token)
            return None
        return token

    def clear_turn_active(self, session_key: str, token: str) -> bool:
        """Compare-and-swap clear an active-turn marker; ``False`` when the entry disappeared or a
        newer turn owns it."""
        return self._persist_turn_marker(session_key, None, None, expected_token=token)

    def turn_strikes(self, max_age_seconds: int, keys: Optional[Iterable[str]] = None) -> dict[str, tuple]:
        """``{key: (conversation, turn_token)}`` naming one interrupted turn each for the stuck-loop
        counter: every crash-left marker :meth:`recover_interrupted_turns` would re-arm (including
        held plugin-platform rows in ``_unparsed_routes``), or the sessions under *keys* (token None
        when recovery would not re-arm theirs). The conversation is the route entry's creation stamp:
        compression rotates ``session_id`` on the same entry, while ``/new``, ``/resume`` and resets
        publish a fresh entry, so only those restart a count."""
        self._ensure_loaded()
        epoch_now = time.time()

        def _conversation(entry: SessionEntry) -> str:
            return entry.created_at.isoformat() if entry.created_at else entry.session_id

        def _entry_for(key: str) -> Optional[SessionEntry]:
            entry = self._entries.get(key)
            if entry is not None:
                return entry
            held = self._unparsed_routes.get(key)
            return _held_row_entry(held) if held is not None else None

        with self._lock:
            if keys is not None:
                out: dict[str, tuple] = {}
                for key in keys:
                    entry = _entry_for(key)
                    if entry is not None:
                        tok = entry.active_turn_token if _is_live_turn_marker(entry, epoch_now, max_age_seconds) else None
                        out[key] = (_conversation(entry), tok)
                return out
            live = {key: (_conversation(entry), entry.active_turn_token) for key, entry in self._entries.items()
                    if _is_live_turn_marker(entry, epoch_now, max_age_seconds)}
            for key, data in self._unparsed_routes.items():
                if key not in live and (entry := _held_row_entry(data)) is not None and _is_live_turn_marker(entry, epoch_now, max_age_seconds):
                    live[key] = (_conversation(entry), entry.active_turn_token)
            return live

    def suspend_sessions(self, session_keys: Iterable[str]) -> list[str]:
        """Suspend every matching session (including held plugin-platform rows) in one save.
        Returns the keys that transitioned from non-suspended to suspended."""
        targets = set(session_keys)
        if not targets:
            return []
        suspended: list[str] = []

        def _suspend(entry: SessionEntry) -> bool:
            if entry.session_key not in targets or entry.suspended:
                return False
            entry.suspended = True
            suspended.append(entry.session_key)
            return True

        self._update_all_entries_locked(_suspend)
        return suspended

    def owes_unanswered_notice(self, platform_message_id: str) -> bool:
        """Whether a cut turn that will not run holds this message and its sender has been told nothing yet
        (``untold_cut_turns``): its row alone does not finish it."""
        with self._lock:
            held = [(turn.session_id, entry.session_key) for entry in self._entries.values()
                    for turn in untold_cut_turns(entry) if not turn.expired]
        for session_id, session_key in held:
            self.hint_session_owner(session_id, session_key)  # a replaced one is in no route: whose store has it?
        return any(self.has_platform_message_id_answerable(sid, platform_message_id)[1] for sid, _key in held)

    def unanswered_told(self, session_key: str, session_id: str) -> None:
        """The notice for *session_id* is stored: what the chat's newer conversation took over of it goes."""
        def _drop(entry: SessionEntry):
            kept = entry.metadata.get(UNANSWERED_KEY) or ()
            left = [one for one in kept if one["session_id"] != session_id]
            if len(left) == len(kept):
                return False
            entry.metadata.pop(UNANSWERED_KEY)
            if left:
                entry.metadata[UNANSWERED_KEY] = left
        self._update_entry_metadata(session_key, _drop)

    def recover_interrupted_turns(self, max_age_seconds: int = 60 * 60) -> int:
        """Promote crash-left turn markers into ``resume_pending`` (unclean startup only).
        Old/invalid markers are cleared without resuming; suspended sessions are never re-armed.
        Returns the number of newly promoted sessions."""
        now, epoch_now = _now(), time.time()
        promoted = 0

        def _promote(entry: SessionEntry) -> bool:
            nonlocal promoted
            if not entry.active_turn_token:
                return False
            if _is_live_turn_marker(entry, epoch_now, max_age_seconds):
                if entry.resume_pending:
                    # A drain-timeout marker is more specific; keep it.
                    if entry.last_resume_marked_at is None:
                        entry.last_resume_marked_at = now
                else:
                    entry.resume_pending = True
                    entry.resume_reason = "restart_interrupted"
                    entry.last_resume_marked_at = now  # freshness starts at discovery
                    promoted += 1
                stamp_cut_turn(entry)
            entry.active_turn_token = None
            entry.active_turn_started_at = None
            return True

        self._update_all_entries_locked(_promote)
        return promoted

    def discard_active_turn_markers(self, keep: Iterable[str] = ()) -> int:
        """Clear orphan turn markers after a verified clean shutdown, but not those with the tokens *keep*."""
        def _discard(entry: SessionEntry) -> bool:
            if entry.active_turn_token in keep or (
                    not entry.active_turn_token and entry.active_turn_started_at is None):
                return False
            entry.active_turn_token = None
            entry.active_turn_started_at = None
            return True
        return self._update_all_entries_locked(_discard)

    def mark_resume_pending(
        self, session_key: str, reason: str = "restart_timeout", *,
        resume_kind: Optional[str] = None, resume_handoff: Optional[str] = None,
        resume_request_id: Optional[str] = None, turn_started_at: Optional[datetime] = None,
    ) -> bool:
        """Mark a session resumable after a restart interruption (keeps the session_id/transcript,
        unlike ``suspend_session``). True if marked. The in-memory mark lives in
        ``_mark_resume_pending_in_memory_locked`` (legacy-alias redirect, never re-arms a
        suspended or /stop'd session); every hedge mark flows through it."""
        self._ensure_loaded()
        with self._lock:
            if not self._mark_resume_pending_in_memory_locked(
                session_key, reason, resume_kind=resume_kind, resume_handoff=resume_handoff,
                resume_request_id=resume_request_id, turn_started_at=turn_started_at,
            ):
                return False
            if getattr(self, "_resume_mark_batch_depth", 0):
                self._resume_mark_batch_dirty = True
                return True
        self._save_index()
        return True

    def begin_resume_mark_batch(self) -> None:
        """Defer the routing-index save of every ``mark_resume_pending`` until the matching
        ``end_resume_mark_batch``. A shutdown pass marks every running session, and a per-mark
        save rewrites the whole index each time (11.1 s for 10 sessions, t_edfc146c).
        Nests; only the outermost end saves."""
        with self._lock:
            self._resume_mark_batch_depth = getattr(self, "_resume_mark_batch_depth", 0) + 1

    def end_resume_mark_batch(self) -> bool:
        """Close a batch; the outermost close persists the deferred marks with ONE full save.

        Returns True when it saved. A failed save is logged and retried ONCE; a second failure
        propagates. No state survives the batch: parity with the pre-batch per-mark saves, where a
        failed save was only covered by the next mark's full rewrite in the same pass.
        """
        with self._lock:
            depth = max(0, getattr(self, "_resume_mark_batch_depth", 0) - 1)
            self._resume_mark_batch_depth = depth
            if depth:
                return False
            dirty = getattr(self, "_resume_mark_batch_dirty", False)
            self._resume_mark_batch_dirty = False
        if not dirty:
            return False
        try:
            self._save_index()
        except Exception as e:
            logger.warning("batched sessions.json save failed, retrying once: %s", e)
            self._save_index()
        return True

    def clear_resume_pending(self, session_key: str, **kw) -> bool:
        """Clear the resume-pending flag after a successful resumed turn; True if cleared.

        ``marked_at`` (optional): the ``last_resume_marked_at`` the caller's turn started from.
        When given, a mark written AFTER that snapshot (a concurrent shutdown drain) is left in
        place — it is not the mark this turn recovered from (FleetReview #1043).

        ``reply_created_at`` (optional): the clear is for a recovered delivery-ledger reply of that
        age. The mark stays when that reply is an earlier turn's (``reply_answers_cut_turn``).
        """
        def _ours(entry: SessionEntry) -> bool:
            if not entry.resume_pending:
                return False
            if "marked_at" in kw and entry.last_resume_marked_at != kw["marked_at"]:
                logger.info(
                    "Keeping resume mark for %s: re-marked during the turn (%s -> %s)",
                    session_key, kw["marked_at"], entry.last_resume_marked_at)
                return False
            if "reply_created_at" in kw and not reply_answers_cut_turn(entry, kw["reply_created_at"]):
                logger.info("Keeping resume mark for %s: the recovered reply is an earlier turn's", session_key)
                return False
            return True

        def _prepare(entry: SessionEntry):
            if not _ours(entry):
                return ("abort", None, None)
            # Save first (off-lock via _persist_entry_candidate). Clearing in memory before a save
            # that fails would let a retry see the flag as cleared and send, while the next boot
            # loads it as still set.
            candidate = entry.to_dict()
            candidate.update(RESUME_RESET)
            return ("write", candidate, entry.last_resume_marked_at)

        def _publish(current: SessionEntry, marked_at: Any) -> bool:
            # A mark written while the clear was being saved is newer than it: prepare again.
            if current.last_resume_marked_at != marked_at or not _ours(current):
                return False
            _reset_resume(current)
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

    def snapshot_stop_targets(
        self,
        keys: Iterable[str],
        *,
        marker_key: Optional[str] = None,
        marker_token: Optional[str] = None,
    ) -> list[StopDurableTarget]:
        """Non-blocking in-memory snapshot of durable stop targets under ``_lock``."""
        unique_keys = tuple(dict.fromkeys(k for k in (*keys, marker_key) if k))
        if not unique_keys:
            return []
        token_key = marker_key or unique_keys[0]
        targets: list[StopDurableTarget] = []
        with self._lock:
            for key in unique_keys:
                entry = self._entries.get(key)
                if entry is None:
                    continue
                expected_token = marker_token if (marker_token and key == token_key) else None
                if expected_token or entry.resume_pending:
                    targets.append(StopDurableTarget(
                        session_key=key,
                        session_id=entry.session_id,
                        expected_token=expected_token,
                        clear_resume=bool(entry.resume_pending),
                        expected_resume_marked_at=entry.last_resume_marked_at,
                    ))
        return targets

    def clear_stopped_turn_state(
        self,
        session_key: str,
        *,
        expected_session_id: Optional[str] = None,
        expected_token: Optional[str] = None,
        clear_resume: bool = False,
        expected_resume_marked_at: Optional[datetime] = None,
    ) -> tuple[bool, bool]:
        """Atomically clear a user-stopped turn's durable recovery markers via CAS.

        Returns ``(cleared_token, cleared_resume)``. Preserves newer owners:
        - Clears ``active_turn_token`` whenever ``expected_token`` matches (unique UUID4 per turn,
          so an in-place compression-child ``session_id`` rotation still clears the stopped token).
        - Clears ``resume_pending`` only when ``clear_resume`` is True, ``expected_session_id``
          still matches (preserving ``/new`` or ``/resume``), no newer active turn owns the entry
          (``active_turn_token`` is None or matches ``expected_token``), and
          ``last_resume_marked_at`` still matches ``expected_resume_marked_at``.
        """
        cleared_token = False
        cleared_resume = False

        def _decide(entry: SessionEntry) -> tuple[bool, bool]:
            clear_token = expected_token is not None and entry.active_turn_token == expected_token
            same_session = expected_session_id is None or entry.session_id == expected_session_id
            same_owner = entry.active_turn_token is None or entry.active_turn_token == expected_token
            same_mark = entry.last_resume_marked_at == expected_resume_marked_at
            clear_rp = clear_resume and same_session and bool(entry.resume_pending) and same_owner and same_mark
            return clear_token, clear_rp

        def _prepare(entry: SessionEntry):
            clear_token, clear_rp = _decide(entry)
            if not clear_token and not clear_rp:
                return ("abort", None, None)
            candidate = entry.to_dict()
            if clear_token:
                candidate["active_turn_token"] = None
                candidate["active_turn_started_at"] = None
            if clear_rp:
                candidate.update(RESUME_RESET)
            return ("write", candidate, (clear_token, clear_rp))

        def _publish(current: SessionEntry, prepared: tuple[bool, bool]) -> bool:
            nonlocal cleared_token, cleared_resume
            clear_token, clear_rp = prepared
            if _decide(current) != prepared:
                return False
            if clear_token:
                current.active_turn_token = None
                current.active_turn_started_at = None
            if clear_rp:
                _reset_resume(current)
            cleared_token, cleared_resume = clear_token, clear_rp
            return True

        self._persist_entry_candidate(session_key, _prepare, _publish)
        return cleared_token, cleared_resume

    def prune_old_entries(self, max_age_days: int) -> int:
        """Drop routing entries idle (by ``updated_at``) for more than max_age_days; suspended
        entries and entries with active background processes are kept. Only the key -> session_id
        mapping is dropped (the transcript stays). ``max_age_days <= 0`` disables. Returns count."""
        if max_age_days is None or max_age_days <= 0:
            return 0
        cutoff = _now() - timedelta(days=max_age_days)
        def _idle(key: str, entry: SessionEntry) -> bool:
            # The callback is keyed by session_key, NOT session_id.
            return (not entry.suspended and entry.updated_at < cutoff
                    and not self._has_active_processes_safe(key, context="prune"))

        self._ensure_loaded()
        with self._lock:
            if self._state.awaits_db_reconcile and not self._routing_file_is_only_copy:
                return 0  # these ages are the file's: state.db may have used the route today
            held = self._unparsed_routes
            removed_keys = [key for key, entry in list(self._entries.items()) if _idle(entry.session_key, entry)]
            # A held route (platform not registered yet) expires on the same clock, or it outlives every peer.
            removed_keys += [key for key, data in held.items()
                             if key not in self._entries and _idle(key, _held_row_entry(data))]
            self._state.drop_routes_locked(removed_keys)
            save = self._routing_save_locked() if removed_keys else None
        if save is not None:
            self._persist_routing_data(*save)
            self._ensure_loaded()  # a fallback-only load reconciles now: state.db drops the routes too
        if removed_keys:
            logger.info("SessionStore pruned %d entries older than %d days",
                        len(removed_keys), max_age_days)
        return len(removed_keys)
