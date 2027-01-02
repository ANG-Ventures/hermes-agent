"""SessionStore transcript I/O: SQLite append with a per-session retry queue, compression-reroute
following, FTS corruption recovery, rewrite/rewind/load. Mixin split out of ``gateway/session.py``;
bound onto ``SessionStore`` via the MRO."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from functools import partial
from agent.turn_context import extract_api_content_sidecar
from gateway import host_pin
from gateway.session_routing_state import SessionStoreHost
from pathlib import Path
from session_rules.origin import known_origin
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from gateway.session import SessionEntry

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.session")


class TranscriptReadError(RuntimeError):
    """Raised when persisted history cannot be read safely."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"transcript read failed for session {session_id}")


#: On a message of the retry queue: no row, but the input it names is taken out of the conversation.
TAKEN_BACK = "taken_back"
#: On one that the writer of its turn gives: a row of that input which was undone since is not it, and it is written.
#: A copy that waited for its row has it in that one.
OF_ITS_TURN = "of_its_turn"


def input_mark(message: dict[str, Any]) -> Optional[str]:
    """The mark of the accepted input *message* is the row of (``gateway_input_owner``), by which it is one row
    whoever writes it. None for any other row."""
    meta = message.get("display_metadata")
    return meta.get("gateway_input_owner") or None if message.get("role") == "user" and isinstance(meta, dict) else None


def write_transcript_row(persistence: Any, session_id: str, message: dict[str, Any], append: Any,
                         written: Any = None) -> None:
    """The one place where a waiting message becomes a row: *append*(session_id, message), but for an accepted input
    only where its mark is not there yet (*written*: ``SessionStore.has_input_owner``, or *persistence* is asked), and
    one that was ``TAKEN_BACK`` is taken out of the conversation instead. Raises what the store raised, and then
    nothing is written: the message goes on waiting."""
    owner = input_mark(message)
    if owner and message.get(TAKEN_BACK):
        if (located := _live_row(persistence, session_id, owner)) is not None:
            persistence.messages.deactivate_message(*located)
    elif not owner or not (written or partial(_has_owner, persistence))(
            session_id, owner, taken_back=not message.get(OF_ITS_TURN)):
        append(session_id, message)


def _has_owner(persistence: Any, session_id: str, owner: str, *, taken_back: bool = False) -> bool:
    """``SessionStore.has_input_owner`` in the store *persistence*."""
    current, seen = persistence.lineage.tip(session_id) or session_id, set()
    while current and current not in seen:
        seen.add(current)
        if persistence.messages.has_gateway_input_owner(current, owner, taken_back=taken_back):
            return True
        row = persistence.sessions.get(current)
        if not row or not persistence.lineage.is_compression_child(row):
            break
        current = row.parent_session_id
    return False


def _live_row(persistence: Any, session_id: str, owner: str) -> Optional[tuple[str, int]]:
    """``SessionStore.live_input_row`` in the store *persistence*."""
    current = persistence.lineage.tip(session_id) or session_id
    row_id = persistence.messages.gateway_input_owner_row(current, owner)
    return None if row_id is None else (current, row_id)


def _answered(rows: list[dict[str, Any]], owner: str, before: str) -> bool:
    """Whether a reply follows the input *owner* in *rows*, before the input *before* if that comes later. One that
    comes after *before* was still waiting for its row, without a reply, when that one ran."""
    at = next((place for place, row in enumerate(rows) if input_mark(row) == owner), None)
    until = next((place for place, row in enumerate(rows) if input_mark(row) == before), len(rows))
    return at is not None and any(row.get("role") == "assistant" for row in rows[at + 1:until])


def _spool_dropped(session_id: str, message: dict[str, Any]):
    """Spool one evicted/undeliverable message to disk (same machinery as the shutdown flush, so it
    is replayed after DB recovery); path or None."""
    try:
        from gateway.shutdown_flush import spool_dropped_transcript_message
        return spool_dropped_transcript_message(session_id, message)
    except Exception:
        return None


# Message keys persisted only for assistant rows (None otherwise).
_ASSISTANT_ONLY_KEYS = (
    "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items",
    "codex_message_items",
)
# Message keys bound straight to a TEXT column. A spooled message is JSON from disk, and a dict or list
# here makes sqlite refuse the whole row.
_BOUND_TEXT_KEYS = ("role", "tool_name", "tool_call_id", "reasoning", "reasoning_content", "platform_message_id")


def _bindable_text(value: Any) -> Any:
    """*value* when sqlite can bind it as is, else its JSON text (``str`` if that fails too). An int
    outside sqlite's signed 64-bit range raises OverflowError even for a TEXT column."""
    if value is None or isinstance(value, (str, float)) or (
            isinstance(value, int) and -2**63 <= value < 2**63):
        return value
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def transcript_append_kwargs(session_id: str, message: dict[str, Any], *, fallback_ts: Any = None) -> dict[str, Any]:
    """``SessionDB.append_message`` kwargs for one transcript row. The live writer and the restart
    replay of the transcript spool (gateway/shutdown_flush.py) both build rows here, so a replayed
    message lands as the row the live drain would have written. Fields are listed rather than
    splatted: a spooled message is arbitrary JSON from disk, and an unexpected key would raise and
    abort the replay. *fallback_ts* applies only to a message with no timestamp at all, because a
    truthiness test would rewrite epoch 0. Values bound straight to a TEXT column are made bindable
    (:func:`_bindable_text`), so one malformed field cannot make the row unwritable."""
    is_assistant = message.get("role") == "assistant"
    timestamp = message.get("timestamp")
    kwargs = {
        "session_id": session_id,
        "role": message.get("role", "unknown"),
        "content": message.get("content"),
        "tool_name": message.get("tool_name"),
        "tool_calls": message.get("tool_calls"),
        "tool_call_id": message.get("tool_call_id"),
        **{k: message.get(k) if is_assistant else None for k in _ASSISTANT_ONLY_KEYS},
        "platform_message_id": message.get("platform_message_id") or message.get("message_id"),
        "observed": bool(message.get("observed")),
        "timestamp": fallback_ts if timestamp is None else timestamp,
        # Exact bytes sent to the API (prompt-cache-stable replay); must survive every
        # persistence path or the next replay diverges.
        "api_content": extract_api_content_sidecar(message),
        # Presentation typing ("internal_notification" for self-injected async-delegation/background
        # notification turns, #82888). DB-only; stripped from provider-bound payloads.
        "display_kind": message.get("display_kind"),
        "display_metadata": message.get("display_metadata"),
        "origin": known_origin(message.get("origin")),
    }
    for key in _BOUND_TEXT_KEYS:
        kwargs[key] = _bindable_text(kwargs[key])
    return kwargs


class SessionTranscriptMixin(SessionStoreHost):
    """SessionStore transcript I/O: SQLite append with a per-session retry queue,
    compression-reroute following, FTS corruption recovery, rewrite/rewind/load."""

    _MAX_PENDING_PER_SESSION = 200  # in-memory pending messages per session (DB broken)
    # Cooldown between FTS5 rebuild attempts (see _rebuild_fts_once); avoids permanently
    # disabling recovery after one failed attempt while still avoiding a rebuild storm against
    # a database that is corrupt on every write.
    _FTS_REBUILD_COOLDOWN_SECONDS = 300
    # Consecutive transcript-append failures for one session before escalating from WARNING to
    # ERROR (see _append_to_transcript_serialized); a session stalled past this many attempts is
    # no longer a transient blip and needs operator attention.
    _TRANSCRIPT_APPEND_FAILURE_ESCALATION_THRESHOLD = 3

    def _compression_tip_for_session_id(
        self, session_id: Optional[str], *, session_key: Optional[str] = None,
    ) -> Optional[str]:
        """Latest compression continuation for *session_id* (heals a mapping left pointing at a
        compressed parent by a restart or failed send)."""
        store = (
            self._persistence_for_key(session_key)
            if session_key else self._persistence_for_session_id(session_id)
        ) if session_id else None
        if store is None:
            return session_id
        try:
            return store.lineage.tip(session_id) or session_id
        except Exception:
            logger.debug("Compression-tip lookup failed for session %s", session_id, exc_info=True)
            return session_id

    def _heal_compression_tip_locked(
        self, entry: SessionEntry, original_session_id: Optional[str],
        canonical_session_id: Optional[str]) -> bool:
        """Rewrite *entry* to the compression continuation if stale. Lock held."""
        if not original_session_id or not canonical_session_id:
            return False
        if entry.session_id != original_session_id or canonical_session_id == original_session_id:
            return False
        logger.info(
            "SessionStore healed compressed session mapping: %s -> %s", entry.session_id,
            canonical_session_id)
        entry.session_id = canonical_session_id
        return True

    def advance_compression_session(
        self, session_key: str, expected_session_id: str, target_session_id: str,
    ) -> Optional[SessionEntry]:
        """CAS-advance one route along an already-verified compression lineage. Unlike
        ``switch_session`` this never ends/reopens SQLite rows (the compression transaction owns
        that). ``None`` means the route moved after the caller's snapshot (e.g. /new) — caller
        must fail closed."""
        if not session_key or not expected_session_id or not target_session_id:
            return None
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None:
                return None
            if entry.session_id == target_session_id:
                return entry
            if not self._heal_compression_tip_locked(entry, expected_session_id, target_session_id):
                return None  # route moved (session_id != expected) or nothing to heal
            save = self._routing_save_locked(session_key)  # bookkeeping: ``updated_at`` stays
        self._persist_routing_data(*save)
        return entry

    def _get_transcript_drain_lock(self):
        """Return the lock that serializes pending-queue drain boundaries."""
        return self._lazy("_transcript_drain_lock", threading.RLock)

    def append_to_transcript(self, session_id: str, message: dict[str, Any], skip_db: bool = False) -> bool:
        """Serialize transcript draining across queue migration boundaries. A session with no usable
        store is NOT skipped: the write is queued and counted like any other failed append, so a
        dead/unopenable state.db escalates and spools instead of dropping turns silently
        (#114266).

        Whether the row is in the store now (*skip_db*: its writer put it there). False: it waits in the
        retry queue, which ends with this process, or in the spool, or it was refused for good."""
        if skip_db:
            return True
        if message.get("observed") and (home := self._placing_home(session_id)) is not None:
            return self._append_observed(home, session_id, message)
        if input_mark(message):
            return self.append_input_once(session_id, {**message, OF_ITS_TURN: True})[0]
        with self._get_transcript_drain_lock():
            return self._append_to_transcript_serialized(self._follow_reroutes(session_id), message)

    def append_input_once(self, session_id: str, message: dict[str, Any], *,
                          spooled: Optional[dict[str, bool]] = None) -> tuple[bool, bool]:
        """The one way an accepted input (a row with an ``input_mark``) gets into the record: ``append_to_transcript``
        comes here with each, whoever calls it. Whether the row is in the store now (one taken out of the
        conversation since counts, unless the message is ``OF_ITS_TURN``), and whether this call added it. One that
        waits in the retry queue or its spool already is not added again. Nothing is raised for a database that cannot be read or written: the row joins the
        queue, in its place before what follows it, and the queue looks for the mark again before it writes
        (``write_transcript_row``). *spooled* (``spooled_inputs``): the writes fail at present, so it only joins the
        queue, unless it is one of these."""
        owner = input_mark(message)
        assert owner
        now = spooled is None
        if message.get(TAKEN_BACK):
            return self.take_back_inputs(session_id, [owner]), False
        with self._get_transcript_drain_lock():
            undone = not message.get(OF_ITS_TURN)
            if self._input_written(session_id, owner, undone):
                return True, False
            current = self._follow_reroutes(session_id)
            if not self._input_waits(current, owner, spooled):
                return self._append_to_transcript_serialized(current, message, now=now), True
            if now:
                if pending := self._dirty_transcripts.get(current):
                    self._drain_transcript_queue(current, pending)
                else:
                    self._drain_spooled_drops(current)
            return now and self._input_written(session_id, owner, undone), False

    def take_back_inputs(self, session_id: str, owners: list[str]) -> bool:
        """Take these accepted inputs out of the conversation (a row is kept, inactive): a turn on a pool computer
        wrote them when it was sent, and the turn ended as one that must leave no message (``gateway.fabric_turn``).
        One that is no row yet becomes none. Whether that is done; if not, a note of it waits in the spool, which
        outlives this process, or in the retry queue if the disk takes none."""
        done = True
        with self._get_transcript_drain_lock():
            for owner in owners:
                current = self._follow_reroutes(session_id)
                with self._transcript_retry_lock:
                    if pending := self._dirty_transcripts.get(current):
                        pending[:] = [message for message in pending if input_mark(message) != owner]
                    pending = self._enqueue_transcript_message(current, {
                        "role": "user", "content": "", TAKEN_BACK: True, "display_metadata": {"gateway_input_owner": owner}})
                done = self._drain_transcript_queue(current, pending)
                with self._transcript_retry_lock:
                    pending = self._dirty_transcripts.get(current)
                    if pending and pending[-1].get(TAKEN_BACK) and _spool_dropped(current, pending[-1]) is not None:
                        self._lazy("_spooled_drop_sessions", set).add(current)
                        pending.pop()
                        if not pending:
                            self._dirty_transcripts.pop(current)
        return done

    def take_back_unanswered(self, session_id: str, owner: str, before: str) -> Optional[bool]:
        """The input *owner* runs again, as the input *before*: take it back unless an answer follows it. True: it is
        not in the conversation now. False: it stays, as it was answered (or was taken back before). None: that
        cannot be told or done yet."""
        from gateway.shutdown_flush import spooled_transcript
        with self._get_transcript_drain_lock():
            try:
                current = self._follow_reroutes(session_id)
                unwritten = [*spooled_transcript(current), *self._dirty_transcripts.get(current, ())]
                if _answered(unwritten, owner, before):     # also when the rest cannot be read
                    return False
                rows = [*self.load_transcript(session_id, repair_alternation=False), *unwritten]
                if _answered(rows, owner, before):
                    return False
                if not any(input_mark(row) == owner for row in rows):
                    return not self.has_input_owner(session_id, owner, taken_back=True)
                return self.take_back_inputs(session_id, [owner]) or None
            except Exception:   # health: allow BLE001 -- whatever could not be read: asked again later
                logger.warning("Session %s cannot be read for an input that runs again", session_id, exc_info=True)
                return None

    def _input_written(self, session_id: str, owner: str, undone: bool) -> bool:
        """False also where it could not be looked at: the writer of the row looks again."""
        try:
            return self.has_input_owner(session_id, owner, taken_back=undone)
        except TranscriptReadError:
            logger.warning("Session %s cannot be read for an input's row", session_id, exc_info=True)
            return False

    def _write_row(self, session_id: str, message: dict[str, Any]) -> None:
        """Write one message of the retry queue or its spool (``write_transcript_row``)."""
        try:
            write_transcript_row(self._persistence_for_session_id(session_id), session_id, message,
                                 self._append_transcript_message, self.has_input_owner)
        except TranscriptReadError as error:
            from persistence.core.errors import StoreQuarantined, StoreReplaced
            if isinstance(error.__cause__, (StoreReplaced, StoreQuarantined)):
                raise error.__cause__      # no later look works either: the queue is diverted, as for a write
            raise

    def takes_no_row(self, session_id: str, ended: bool) -> str:
        """Why no row of the session can ever be written, or "": a compression ended it and it has no live child; or,
        for one no chat is in any more (*ended*), the store its rows go to has no such session. Also "" when that
        cannot be read."""
        try:
            current = self._follow_reroutes(session_id)
            store = self._persistence_for_session_id(current)
            row = store.sessions.get(current) if store is not None else None
            if store is not None and row is None:
                return "no longer exists" if ended else ""
            if row is not None and row.end_reason == "compression" and not self._live_compression_child(current):
                return "was ended by a compression and has no live continuation"
        except Exception:   # health: allow BLE001 -- whatever the read raised: not known to take none
            logger.debug("Session %s could not be looked up", session_id, exc_info=True)
        return ""

    def spooled_inputs(self) -> dict[str, bool]:
        """The marks of the accepted inputs that wait in the spool on disk, and of each whether it is taken back there."""
        from gateway.shutdown_flush import spooled_transcript
        marks: dict[str, bool] = {}
        for row in spooled_transcript():
            if mark := input_mark(row):
                marks[mark] = marks.get(mark, False) or bool(row.get(TAKEN_BACK))
        return marks

    def _input_waits(self, session_id: str, owner: str, spooled: Optional[dict[str, bool]] = None) -> bool:
        with self._transcript_retry_lock:
            pending = list(self._dirty_transcripts.get(session_id, ()))
        return (any(input_mark(message) == owner for message in pending)
                or owner in (self.spooled_inputs() if spooled is None else spooled))

    def _placing_home(self, session_id: str) -> Optional[Path]:
        """The home of the profile the session is of, when its chats can be placed (``placement.sessions:
        fabric``). None when they cannot, and when that cannot be told: the row is then written as any other.
        By the store the row goes to, not by the scope bound here: a bot of one profile observes for a session
        of another."""
        try:
            home = host_pin.home_of(self._persistence_for_session_id(session_id))
            return home if host_pin.switched_on(home) else None
        except Exception:   # health: allow BLE001 -- whatever it raised: the row is written as before
            logger.debug("fabric: the home of session %s could not be told", session_id, exc_info=True)
            return None

    def _append_observed(self, home: Path, session_id: str, message: dict[str, Any]) -> bool:
        """An adapter's note of a message no turn ran for, in a profile whose chats can be placed: a chat on a
        pool computer, which never sees this row, is owed a line of it (``host_pin.writing_outside_a_turn``).

        An adapter calls this on the event loop, where ``host_pin.mirror_lock`` is taken at once or not at all.
        When a delivery, a `/merge` or a placement holds it, the row is still written here and now (after its
        marker, which needs no lock: a placement that looks later finds it), so a gateway that stops next has
        it. Only the look for the chat's computer waits for the lock (``host_pin.note_when_free``): a placement
        that looked before the marker is found by it. That a look is due is on the disk before the row
        (``host_pin.note_look``), so a gateway killed before it is made still owes the line."""
        stored: Optional[bool] = None       # None: not given to the store yet
        try:
            with host_pin.writing_outside_a_turn(home, session_id), self._get_transcript_drain_lock():
                stored = self._append_to_transcript_serialized(self._follow_reroutes(session_id), message)
        except BlockingIOError:
            if stored is None:
                host_pin.note_mirrored(home, session_id)
            noted = host_pin.note_look(home, session_id)
            if stored is None:
                with self._get_transcript_drain_lock():
                    stored = self._append_to_transcript_serialized(self._follow_reroutes(session_id), message)
            host_pin.note_when_free(home, session_id, noted)
        return bool(stored)

    def _follow_reroutes(self, session_id: str) -> str:
        """Follow the compression reroute chain (cycle-guarded)."""
        reroutes = self._lazy("_transcript_reroutes", dict)
        seen = set()
        while session_id in reroutes and session_id not in seen:
            seen.add(session_id)
            session_id = reroutes[session_id]
        return session_id

    def _enqueue_transcript_message(self, session_id: str, message: dict[str, Any]) -> list:
        """Queue *message* (retry lock held); evicts + spools the oldest past the cap."""
        pending = self._dirty_transcripts.setdefault(session_id, [])
        pending.append(dict(message))
        # Cap pending messages per session to avoid unbounded memory growth when the DB is persistently
        # broken. Spool the evicted oldest message to the on-disk pending spool (same machinery
        # flush_pending_to_file uses at shutdown) so a runtime cap rotation does not silently discard it
        # (#78182); it is replayed on the next successful transcript flush.
        if len(pending) > self._MAX_PENDING_PER_SESSION:
            spool_path = _spool_dropped(session_id, pending.pop(0))
            if spool_path is not None:
                self._lazy("_spooled_drop_sessions", set).add(session_id)
                logger.warning(
                    "Session DB transcript pending queue full for %s (cap=%d); spooled oldest "
                    "message to %s for replay after DB recovery", session_id,
                    self._MAX_PENDING_PER_SESSION, spool_path)
            else:
                logger.warning(
                    "Session DB transcript pending queue full for %s (cap=%d); dropping oldest "
                    "message to make room (on-disk spool unavailable)", session_id,
                    self._MAX_PENDING_PER_SESSION)
        return pending

    def _divert_transcript_after_db_replaced(
        self, session_id: str, queue_session_id: str, exc: Exception
    ) -> None:
        """Stop SQLite writes on a replaced/quarantined handle and divert the backlog to the on-disk
        spool + JSONL fallback: retrying cannot succeed and the FTS rebuild must never run here."""
        logger.error(
            "Session DB refused further writes on this handle for %s (%s); stopping SQLite writes "
            "and diverting pending transcripts to the on-disk fallback: %s", session_id,
            type(exc).__name__, exc)
        with self._transcript_retry_lock:
            remaining = list(self._dirty_transcripts.get(queue_session_id, []))
            self._dirty_transcripts.pop(queue_session_id, None)
            self._transcript_append_failures.pop(session_id, None)
        for dropped in remaining:
            if _spool_dropped(session_id, dropped) is None:
                logger.warning("pending fallback failed for replaced state.db transcript on %s", session_id)
        try:
            from hermes_constants import get_hermes_home
            from session_rescue import divert_session_transcript_jsonl
            divert_session_transcript_jsonl(session_id, remaining, sessions_dir=get_hermes_home() / "sessions")
        except Exception:
            logger.warning(
                "JSONL divert failed for replaced state.db transcript on %s", session_id,
                exc_info=True)

    def _live_compression_child(self, session_id: str) -> str:
        """Transitive compression tip of *session_id* if it is a different, still-live row, else ""
        (a depth-1 lookup misses multi-hop lineages). Uses the PARENT's proven owner handle: the
        child's id is unpublished until its write succeeds, so a by-id lookup would hit the ambient
        store."""
        owner = self._persistence_for_session_id(session_id)
        tip = owner.lineage.tip(session_id) if owner is not None else None
        if tip and tip != session_id:
            tip_row = owner.sessions.get(tip)
            if tip_row is not None and tip_row.ended_at is None:
                return str(tip)
        return ""

    def _migrate_transcript_queue_to_child(
        self, session_id: str, queue_session_id: str, child_id: str, pending: list, msg
    ) -> list:
        """Move the retry queue + failure counter from parent to child and record the reroute (retry
        lock held); returns the child's pending list. Older parent backlog must precede messages
        already queued directly on the child; routing is published only AFTER the queue moved
        (caller), so new child writes cannot bypass older parent backlog."""
        if pending and pending[0] is msg:
            pending.pop(0)
        existing_child_pending = self._dirty_transcripts.get(child_id, [])
        if pending:
            pending.extend(existing_child_pending)
            self._dirty_transcripts[child_id] = pending
        elif existing_child_pending:
            pending = existing_child_pending
        self._dirty_transcripts.pop(queue_session_id, None)
        previous_failures = self._transcript_append_failures.pop(queue_session_id, 0)
        if previous_failures:
            self._transcript_append_failures[child_id] = max(
                previous_failures, self._transcript_append_failures.get(child_id, 0))
        self._transcript_reroutes[session_id] = child_id
        return pending

    def _publish_transcript_reroute(self, session_id: str, child_id: str) -> None:
        """Repoint every route at the compression child and save (index authoritative again)."""
        self._ensure_loaded()
        with self._lock:
            repointed = [key for key, entry in self._entries.items() if entry.session_id == session_id]
            for key in repointed:
                self._entries[key].session_id = child_id
            save = self._routing_save_locked(*repointed)
        self._persist_routing_data(*save)
        self._session_owner_hints.pop(child_id, None)

    def _append_to_transcript_serialized(self, session_id: str, message: dict[str, Any], now: bool = True) -> bool:
        """Append a message to a session's transcript (SQLite), draining the per-session retry
        queue (*now*). True when the queue, and so the message, is written.

        Args: skip_db: When True, skip the SQLite write. Used when the agent already persisted messages to
        SQLite via its own _flush_messages_to_session_db(), preventing the duplicate-write bug (#860).
        """
        with self._transcript_retry_lock:
            pending = self._enqueue_transcript_message(session_id, message)
            # Fork feature (/undo /redo): a fresh user message invalidates the redo stack.
            if message.get("role") == "user":
                try:
                    from hermes_undo import on_user_message_appended
                    on_user_message_appended(session_id)
                except Exception as e:
                    logger.debug("redo clear on user append failed: %s", e)
        return now and self._drain_transcript_queue(session_id, pending)

    def _drain_transcript_queue(self, session_id: str, pending: list) -> bool:
        """Write the session's retry queue *pending* (not empty; drain lock held), oldest first. True when all
        of it is written; on False what was not stays queued, is spooled, or was refused for good."""
        msg = pending[0]
        queue_session_id = session_id

        def _ack_head() -> bool:
            """Pop the acknowledged head (retry lock held). True if queue drained."""
            if pending and pending[0] is msg:
                pending.pop(0)
            if not pending:
                self._dirty_transcripts.pop(queue_session_id, None)
                self._transcript_append_failures.pop(session_id, None)
                return True
            return False

        # DB write outside the retry lock so other sessions can append.
        while True:
            spool_exc = None
            try:
                # Spooled backlog (cap eviction, a stalled session, a boot hold-back) is older than
                # ``msg``: replay it first. While any of it stays on disk ``msg`` stays queued, since
                # writing it now would give it a lower row id than that backlog for good. The replay's
                # own error is raised so the repair/divert handling below still classifies it.
                spool_exc = self._drain_spooled_drops(session_id)
                if spool_exc is not None:
                    raise spool_exc
                self._write_row(session_id, msg)
            # health: allow BLE001 -- moved unchanged: classified below, then queued, spooled or logged
            except Exception as exc:
                from persistence.core.errors import CompressionClosed, StoreQuarantined, StoreReplaced
                if isinstance(exc, (StoreReplaced, StoreQuarantined)):
                    self._divert_transcript_after_db_replaced(session_id, queue_session_id, exc)
                    return False
                if isinstance(exc, CompressionClosed):
                    # Adopt only a different, still-live compression tip, else fail closed.
                    _owner_key = self._owner_key_for_session_id(session_id)
                    child_id = self._live_compression_child(session_id)
                    if child_id:
                        # Record the child's owner BEFORE writing to it (the reroute is published
                        # only after the write succeeds — load-bearing for backlog order).
                        if _owner_key:
                            self._session_owner_hints[child_id] = _owner_key
                        try:
                            self._write_row(child_id, msg)
                        # health: allow BLE001 -- moved unchanged: takes the retry path below, which logs it
                        except Exception as reroute_exc:
                            exc = reroute_exc
                        else:
                            with self._transcript_retry_lock:
                                pending = self._migrate_transcript_queue_to_child(
                                    session_id, queue_session_id, child_id, pending, msg)
                                queue_session_id = child_id
                            self._publish_transcript_reroute(session_id, child_id)
                            if not pending:
                                return True
                            msg = pending[0]
                            session_id = child_id
                            continue
                    else:
                        # Permanent routing invariant failure, not a transient outage: drop it so it
                        # cannot poison later writes.
                        with self._transcript_retry_lock:
                            _ack_head()
                        logger.error(
                            "Session DB transcript append rejected for compression-ended %s with "
                            "no unique live child; not retrying", session_id)
                        return False
                if self._is_fts_corruption_error(exc) and self._rebuild_fts_once():
                    if spool_exc is not None:
                        continue  # repaired: drain the older spool again before ``msg``
                    try:
                        self._write_row(session_id, msg)
                    # health: allow BLE001 -- moved unchanged: takes the retry path below, which logs it
                    except Exception as retry_exc:
                        exc = retry_exc
                    else:
                        with self._transcript_retry_lock:
                            if _ack_head():
                                return True
                            msg = pending[0]
                        continue
                with self._transcript_retry_lock:
                    failures = self._transcript_append_failures.get(session_id, 0) + 1
                    self._transcript_append_failures[session_id] = failures
                if failures >= self._TRANSCRIPT_APPEND_FAILURE_ESCALATION_THRESHOLD:
                    spooled = self._spool_stalled_backlog(session_id, queue_session_id)
                    logger.error(
                        "Session DB transcript append failed for %s (failure_count=%d, "
                        "pending=%d, spooled_to_disk=%d); session is stalled and needs operator "
                        "attention: %s", session_id, failures, len(pending), spooled, exc)
                else:
                    logger.warning(
                        "Session DB transcript append failed for %s (failure_count=%d, pending=%d); "
                        "will retry: %s", session_id, failures, len(pending), exc)
                return False
            else:
                with self._transcript_retry_lock:
                    queue_empty = _ack_head()
                    if not queue_empty:
                        msg = pending[0]
                if queue_empty:
                    return True
                continue

    def _spool_stalled_backlog(self, session_id: str, queue_session_id: str) -> int:
        """Move a stalled session's in-memory backlog (oldest first) to the on-disk pending spool so
        a crash/restart during the outage no longer loses it (#114266): ``recover_pending_to_db``
        replays it at boot, ``_drain_spooled_drops`` before the next live write. Stops at the first
        spool failure so order holds; whatever stays in memory remains under the cap."""
        with self._transcript_retry_lock:
            pending = self._dirty_transcripts.get(queue_session_id, [])
            backlog = list(pending)
        spooled = 0
        for message in backlog:
            if _spool_dropped(session_id, message) is None:
                break
            spooled += 1
        if spooled:
            with self._transcript_retry_lock:
                self._lazy("_spooled_drop_sessions", set).add(session_id)
                del pending[:spooled]
                if not pending:
                    self._dirty_transcripts.pop(queue_session_id, None)
        return spooled

    def _drain_spooled_drops(self, session_id: str) -> Exception | None:
        """Replay cap-dropped spooled transcript messages after DB recovery; return the replay
        failure while some of them are still on disk, else None. Best-effort: replay failures keep
        the spool files for the next successful flush; nothing here may raise."""
        spooled_sessions = getattr(self, "_spooled_drop_sessions", None)
        if not spooled_sessions or session_id not in spooled_sessions:
            return None
        failures: list[Exception] = []

        def replay(message: dict[str, Any]) -> None:
            try:
                self._write_row(session_id, message)
            except Exception as exc:
                failures.append(exc)
                raise

        try:
            from gateway.shutdown_flush import drain_transcript_spool
            # Inside an outage the append that follows logs/escalates the same failure; the
            # replay attempt is only the order-preserving probe, so its failure stays at DEBUG.
            with self._transcript_retry_lock:
                known_failing = bool(self._transcript_append_failures.get(session_id))
            _replayed, remaining = drain_transcript_spool(
                session_id, replay, db_known_failing=known_failing)
            if not remaining:
                with self._transcript_retry_lock:
                    spooled_sessions.discard(session_id)
                return None
            return failures[-1] if failures else RuntimeError(
                f"older spooled transcript rows for {session_id} still pending")
        except Exception as exc:
            logger.warning("Failed to drain transcript spool for %s: %s", session_id, exc)
            return None

    def mark_spooled_drop_sessions(self, session_ids) -> None:
        """Have each session's next transcript write drain the on-disk spool first. Boot recovery marks
        the sessions it held back, so their next live row cannot land ahead of those files."""
        if not session_ids:
            return
        with self._transcript_retry_lock:
            self._lazy("_spooled_drop_sessions", set).update(session_ids)

    def _append_transcript_message(self, session_id: str, message: dict[str, Any]) -> None:
        """Write one transcript row. Only ``write_transcript_row`` calls it, which looks for an input's mark first."""
        store = self._persistence_for_session_id(session_id)
        if store is None:
            # Named profile with no resolvable home yet: defer (caller queues) instead of writing
            # into the ambient store.
            raise RuntimeError(
                f"no owning session store for {session_id}; deferring transcript write")
        from persistence.conversation.messages import NewMessage
        fields = transcript_append_kwargs(session_id, message)
        del fields["session_id"]
        store.messages.append(session_id, NewMessage(**fields))

    @staticmethod
    def _is_fts_corruption_error(exc: Exception) -> bool:
        """True only when the failure is provably scoped to the FTS index. A bare SQLITE_CORRUPT
        can mean structural B-tree damage; only errors naming ``messages_fts`` or classified as FTS-scoped
        (``SearchIndexCorrupt``) may authorize the one-shot
        rebuild-and-retry; everything else takes the retry path.

        A generic ``database disk image is malformed`` (bare SQLITE_CORRUPT) can mean structural damage to
        canonical B-trees, not just the FTS shadow tables — treating it as FTS-only here made the store
        rebuild the index and retry transcript writes against a structurally corrupt database (#97940).
        """
        if "messages_fts" in str(exc).lower():
            return True
        from persistence.core.errors import SearchIndexCorrupt
        return isinstance(exc, SearchIndexCorrupt)

    def _rebuild_fts_once(self) -> bool:
        """Attempt FTS5 ``rebuild``, at most once per ``_FTS_REBUILD_COOLDOWN_SECONDS`` window;
        True if any index was rebuilt.

        A permanent one-shot flag meant a single rebuild failure (e.g. a transient WAL
        split-brain guard hit) permanently disabled recovery for the life of the process, even
        though later corruption on the same store could be fixable. Retrying on a cooldown lets
        the store try again after the underlying condition (e.g. a foreign holder) has likely
        cleared, without hammering a database that is corrupt on every write.
        """
        now = time.monotonic()
        last_attempt = self._fts_rebuild_last_attempt_at
        if last_attempt is not None and (now - last_attempt) < self._FTS_REBUILD_COOLDOWN_SECONDS:
            return False
        store = self._scoped_persistence()
        if store is None or not store.capabilities.full_text_search:
            return False
        self._fts_rebuild_last_attempt_at = now
        # WAL split-brain guard: the rebuild answers 0 while a foreign process holds state.db.
        try:
            rebuilt = store.search.rebuild_search_index()
        except Exception as exc:
            logger.warning("Session DB FTS rebuild failed: %s", exc)
            return False
        if rebuilt:
            logger.warning("Rebuilt %d Session DB FTS index(es) after append corruption", rebuilt)
        return rebuilt > 0

    def _clear_dirty_transcript(self, session_id: str) -> None:
        """Drop queued pending messages so a rewrite/rewind doesn't re-insert them."""
        with self._transcript_retry_lock:
            self._dirty_transcripts.pop(session_id, None)
            self._transcript_append_failures.pop(session_id, None)

    def has_platform_message_id(self, session_id: str, platform_message_id: str,
                                unless_flag: Optional[str] = None) -> bool:
        """Whether a message with this platform_message_id is persisted (False without a DB).

        Thin wrapper over ``messages.has_platform_message_id``. Returns False when no DB is available
        (in-memory sessions). Used by the gateway's transient-failure dedupe guard (#47237).
        ``unless_flag``: rows whose ``display_metadata`` sets that flag do not count.
        """
        store = self._persistence_for_session_id(session_id)
        if not store:
            return False
        try:
            if unless_flag:
                return store.messages.has_platform_message_id(session_id, platform_message_id, unless_flag=unless_flag)
            return store.messages.has_platform_message_id(session_id, platform_message_id)
        except Exception:
            logger.debug("has_platform_message_id lookup failed", exc_info=True)
            return False

    def knows_platform_message_id_answerable(self, platform_message_id: str, adapter: Any) -> tuple[bool, bool]:
        """``has_platform_message_id_answerable`` over every session of every profile ``adapter``'s bot can run in: a
        message can be answered in another session than its channel's (a new thread, the session before a reset).
        Only for a platform whose message ids are unique across its chats.

        With several bots in one gateway a message that names two of them runs once for each, so only a session that
        names this bot as its receiver proves that the message was handled. A session that names another bot or none
        does not, and an adapter whose bot is unknown has no proof at all."""
        from gateway.auto_resume import UNANSWERED_VOICE_NOTE_KEY
        from gateway.session import _session_key_namespace
        from gateway.session_identity import receiving_bot
        try:
            keys: dict[Optional[str], Optional[str]] = {None: None}  # profile -> a routing key that names its store
            bot = None
            if self.config.multiplex_profiles:
                if (bot := receiving_bot(adapter)) is None:
                    return (True, False)
                # An archived session leaves the routing index but keeps its rows, so the bot's own profile and the
                # targets of its routes are asked whether or not a live session names them.
                served = [bot.profile, *(route.profile for route in self.config.profile_routes
                                         if route.platform == adapter.platform.value
                                         and route.bot_profile == bot.route_owner)]
                routed = [key for key, entry in list(self._entries.items()) if entry.transport_profile == bot.profile]
                keys.update({self._named_profile_for_key(key): key for key in (
                    *(f"{_session_key_namespace(profile)}:" for profile in served), *routed)})
            for profile, key in keys.items():
                if profile is not None and self._profile_home_for_key(key) is None:
                    continue  # a deleted profile has no store left to ask
                store = self._persistence_for_key(key)
                if store is None:
                    return (False, False)
                if store.messages.knows_platform_message_id(
                        platform_message_id, unless_flag=UNANSWERED_VOICE_NOTE_KEY,
                        transport_profile=bot and bot.profile):
                    return (True, True)
            return (True, False)
        except Exception:
            logger.debug("knows_platform_message_id lookup failed", exc_info=True)
            return (False, False)

    def transcript_route(self, session_id: str) -> str:
        """The session id ``load_transcript`` reads for *session_id* (reroutes, then compression tip)."""
        return self._compression_tip_for_session_id(self._follow_reroutes(session_id)) or session_id

    def upgrade_post_stop_voice_note(self, session_id: str, message_id: str, content: str) -> bool:
        """Replace the content of the post-/stop voice note row (written at cancel time with the
        could-not-be-transcribed marker) with its transcript, in place, on the route
        ``load_transcript`` reads. False when the row is gone (rewritten, compacted away): the marker
        and its audio path then stay as the record."""
        from gateway.auto_resume import POST_STOP_VOICE_NOTE_KEY
        with self._get_transcript_drain_lock():
            session_id = self.transcript_route(session_id)
            store = self._persistence_for_session_id(session_id)
            if store is None:
                return False
            row_ids = store.messages.active_user_row_ids_flagged(session_id, str(message_id), POST_STOP_VOICE_NOTE_KEY)
            return bool(row_ids) and store.messages.set_user_message_content(session_id, row_ids[-1], content) > 0

    def tool_attempt_counts(self, session_id: str, message_uid: str) -> dict[str, int]:
        tip = self._compression_tip_for_session_id(self._follow_reroutes(session_id))
        store = self._persistence_for_session_id(tip) if tip else None
        if not tip or store is None:
            # No store to ask is "could not read", never "nothing recorded".
            raise TranscriptReadError(session_id)
        return store.messages.tool_attempt_counts(tip, message_uid)

    def transcript_tail_role(self, session_id: str) -> Optional[str]:
        """Role of the newest live conversation row on the route ``load_transcript`` reads (``None``
        when empty, no DB, or the read fails — the boundary write would fail the same way)."""
        resolved_id = self._compression_tip_for_session_id(self._follow_reroutes(session_id))
        if not resolved_id:
            return None
        session_id = resolved_id
        store = self._persistence_for_session_id(session_id)
        if not store:
            return None
        try:
            return store.messages.latest_conversation_role(session_id)
        except Exception:
            logger.debug("transcript tail lookup failed for %s", session_id, exc_info=True)
            return None

    def load_transcript_rows(self, session_id: str) -> list[dict[str, Any]]:
        """``load_transcript`` WITHOUT the alternation repair: one dict per durable row, on the same
        route. For readers that index the transcript by ROW (the /merge delta slices at
        ``_branch_point_len``, a count of copied rows): the repaired replay folds consecutive user
        rows (a /fork notice after a mid-turn parent, two notices on a re-forked branch) and is
        shorter than the row count, so an index into it lands past the child's first prompt."""
        return self.load_transcript(session_id, repair_alternation=False)

    def rewrite_transcript(
        self, session_id: str, messages: list[dict[str, Any]], active_only: bool = False,
        reject_active_turn_lease: bool = False, archive_dropped: bool = False) -> bool:
        """Replace a session's transcript (/retry, /compress). DESTRUCTIVE by default:
        ``active_only=False`` DELETEs every row incl. soft-archived compaction history (pass
        ``active_only=True`` for sessions that may carry archived rows). True when the write lands
        or there is no DB, False on failure — callers committing a destructive change on top
        (/compress repointing) must check it. ``reject_active_turn_lease`` is for user-initiated
        rewrites that do not own the cross-process turn lease. ``archive_dropped`` keeps the replaced
        live rows as rewound ones instead of deleting them (implies ``active_only``)."""
        store = self._persistence_for_session_id(session_id)
        if not store:
            return True
        from persistence.conversation.messages import NewMessage, ReplaceMode
        with self._get_transcript_drain_lock():
            try:
                # Even when the current agent doesn't "own" persistence, the session on disk may already
                # carry compaction-archived rows — e.g. after a model switch or a /restore, both of which
                # mint a fresh agent with _session_db_created=False (so the check above is False) yet leave
                # the durable archived transcript in place. A full-history replace would DELETE those
                # archived rows just like the owned-agent case. Guard against it by replacing ONLY the live
                # (active=1) set unconditionally: on a fresh create/fork every row is active=1, so
                # active-only replace is behaviorally identical to the full replace — and when archived rows
                # DO exist they survive. An existence probe here (has_archived_messages) would fail OPEN
                # into the destructive replace on any DB error and can race a concurrent archive_and_compact
                # — the same probe failure mode #80216's /retry fix (gateway/slash_commands.py) deliberately
                # avoids.
                from session_rules.recovery import without_projected_orphans
                durable = without_projected_orphans(messages)
                replaced = store.messages.replace_transcript(
                    session_id, [NewMessage.from_live(message) for message in durable],
                    ReplaceMode.ARCHIVE_DROPPED if archive_dropped
                    else ReplaceMode.PRESERVE_EXISTING_ARCHIVE if active_only else ReplaceMode.DESTRUCTIVE,
                    reject_active_turn_lease=reject_active_turn_lease)
            except Exception as e:
                logger.debug("Failed to rewrite transcript in DB: %s", e)
                return False
            # Each written row's identity goes back onto its message dict, as a stored insert stamps it.
            for message, row in zip(durable, replaced.rows):
                message["message_uid"] = row.message_uid
                if row.tool_call_uids:
                    message["_tool_call_uids"] = dict(row.tool_call_uids)
                if row.tool_call_uid:
                    message["_tool_call_uid"] = row.tool_call_uid
                message["timestamp"], message["_row_id"] = row.timestamp, int(row.id)
                if row.db_row_snapshot is not None:
                    message["_db_row_snapshot"] = row.db_row_snapshot
            self._clear_dirty_transcript(session_id)
            # Fork feature (/undo /redo): a rewrite hard-deletes and renumbers rows, so any
            # in-memory undo/redo stack now references dead ids; invalidate it.
            try:
                import hermes_undo
                hermes_undo.clear_state(session_id)
            except Exception as e:
                logger.debug("rewrite_transcript: undo-state clear skipped: %s", e)
            return True

    def is_published_compression_child(self, parent_session_id: str, child_session_id: str) -> bool:
        """True when *child_session_id* is an atomically-published compression continuation of
        *parent_session_id*: ``publish_compression_child()`` wrote the handoff (plus any cloned
        foreign-tail rows) in the SAME transaction that ended the parent with
        ``end_reason='compression'``, so the child transcript is already durable on disk.

        Rewriting such a child is redundant AND destructive: the in-memory handoff lacks the rows
        cloned during publication, and a failed rewrite reports a false "failed to persist
        compressed transcript" over a committed compression. Fails open (False) on any DB error so
        callers fall back to the rewrite."""
        if not parent_session_id or not child_session_id:
            return False
        # The child id is not routed yet; the parent is, and it was ended in the same publish transaction.
        store = self._persistence_for_session_id(parent_session_id)
        if store is None:
            return False
        try:
            child = store.sessions.get(child_session_id)
            if not child or child.parent_session_id != parent_session_id:
                return False
            if not store.lineage.is_compression_child(child):
                return False
            return store.messages.active_watermark(child_session_id).last_active is not None
        except Exception:
            logger.debug("published-compression-child probe failed for %s", child_session_id, exc_info=True)
            return False

    def persist_rotated_compression_child(
            self, parent_session_id: str, child_session_id: str, messages: list[dict[str, Any]]) -> bool:
        """Make a rotated compression child durable before the live entry is repointed: a published
        child already is, anything else gets *messages* written by the destructive rewrite."""
        return (self.is_published_compression_child(parent_session_id, child_session_id)
                or self.rewrite_transcript(child_session_id, messages))

    def has_input_owner(self, session_id: str, owner: str, *, taken_back: bool = False) -> bool:
        """Find this accepted input on the canonical live continuation and its ancestors.

        Content and unrelated writers cannot establish ownership. Query only existence;
        compaction archives can contain many megabytes that replay never needs to load.
        *taken_back*: also a row that was taken out of the conversation since (``take_back_inputs``, a rewind).
        """
        try:
            current = self._follow_reroutes(session_id)
            return _has_owner(self._persistence_for_session_id(current), current, owner, taken_back=taken_back)
        except Exception as e:
            raise TranscriptReadError(session_id) from e

    def live_input_row(self, session_id: str, owner: str) -> Optional[tuple[str, int]]:
        """``(live session id, row id)`` of this accepted input's ACTIVE user row on the canonical
        live continuation (a compression child the entry has not caught up with included), or
        ``None`` when no active row carries it. Refusal cleanup targets this exact row: the newest
        user turn may be an earlier exchange (an internal notification's row is not one) or a
        mid-turn correction."""
        current = self._follow_reroutes(session_id)
        store = self._persistence_for_session_id(current)
        return _live_row(store, current, owner) if store else None

    def load_transcript(self, session_id: str, *, repair_alternation: bool = True) -> list[dict[str, Any]]:
        """Load all messages from a session's transcript (state.db is canonical). Reads follow the
        same routing writes use — the in-memory reroute map, then the durable compression tip —
        otherwise the transcript "vanishes" while every message sits under the child.

        ``repair_alternation`` (default) heals a durable user;user wedge once for live replay. The restart
        resume note passes False: that repair prunes the unanswered tool calls the note has to name."""
        if not self._persistence_for_session_id(session_id):
            return []
        session_id = self._follow_reroutes(session_id)
        with contextlib.suppress(Exception):
            # Durable successor survives restart; the reroute map doesn't.
            store = self._persistence_for_session_id(session_id)
            session_id = store.lineage.tip(session_id) or session_id
        try:
            from persistence.conversation.messages import ConversationRequest
            store = self._persistence_for_session_id(session_id)
            return [m.as_openai_message() for m in store.messages.read_conversation(
                session_id, ConversationRequest(repair_alternation=repair_alternation))]
        except Exception as e:
            # Empty history is valid data; a failed canonical read is not — live-replay callers
            # must fail closed, not start from [].
            logger.error(
                "Transcript read failed for session %s; refusing to treat the conversation as "
                "empty: %s", session_id, e, exc_info=True)
            raise TranscriptReadError(session_id) from e

    def retain_refused_turn_for_display(
        self, session_id: str, *, notice: str, boundary_row_id: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Take the newest (safety-refused) user turn out of the MODEL context — exactly as
        :meth:`rewind_session` does — while KEEPING the user's message visible in the chat as a
        greyed refused notice (``messages.retain_refused_turn_for_display``). The owner (gateway /
        Bot Chat) calls this after the turn lease releases. ``boundary_row_id`` is the refused run's
        original durable boundary (captured by the refusal handler); without it the target is guessed
        from the newest user turn. Returns ``{\"retained\": True}`` on success, or ``None`` (no DB / no
        rewindable turn / persistence failure); best-effort, so a refusal never crashes turn teardown.
        """
        store = self._persistence_for_session_id(session_id)
        if not store:
            return None
        with self._get_transcript_drain_lock():
            try:
                retained = store.messages.retain_refused_turn_for_display(
                    session_id, notice=notice, boundary_row_id=boundary_row_id)
            except Exception as e:  # health: allow BLE001 -- best-effort; a refusal must never crash teardown
                logger.debug("retain_refused_turn_for_display: failed: %s", e)
                return None
            if not retained:
                return None
            self._clear_dirty_transcript(session_id)
            return {"retained": True}

    def rewind_session(
        self, session_id: str, n: int = 1, *, require_retryable_composite: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Back up ``n`` half-turns / user turns. Two callers, two contracts (fork parity):

        - Plain path (gateway ``/undo [N]``): delegates to the shared undo core
          (``hermes_undo.undo``) via ``_rewind_via_undo_core``, soft-deleting rows. Returns a
          result dict (has ``rewound_ids``), ``None`` (healthy empty), ``{"status": "busy"}``
          (retryable: transient lock/busy DB error or the mid-flush ``RewindWouldOrphanError``)
          or ``{"status": "error"}`` (any other exception) so the caller reports HONESTLY — never
          a false "Nothing to undo".
        - ``require_retryable_composite=True`` (gateway ``/retry`` on a composite carrier): the
          selected turn must be a composite carrier whose live payload is losslessly replayable
          as text; that replay-policy ``ValueError`` propagates so /retry can explain why the
          carrier is unsafe. Returns ``{"rewound_count", "turns_undone", "target_text", "undo_since"}`` or
          ``None``; ``n`` clamps to the oldest user turn.
        """
        store = self._persistence_for_session_id(session_id)
        if not store:
            return None
        from persistence.conversation.messages import RewindTargetUnavailable
        with self._get_transcript_drain_lock():
            if not require_retryable_composite:
                # Serialize against pending-queue drains/appends; the fork's undo core owns the
                # DB mutation, this lock owns the in-process ordering.
                return self._rewind_via_undo_core(session_id, n)
            try:
                outcome = store.messages.rewind_user_turn(
                    session_id, -max(n, 1), require_retryable=True, require_composite=True)
            except RewindTargetUnavailable as e:
                logger.debug("rewind_session: %s", e)
                return None
            except ValueError:
                raise
            except Exception as e:
                logger.debug("rewind_session: rewind failed: %s", e)
                return None
            self._clear_dirty_transcript(session_id)
            from agent.checkpoints.undo_hint import undo_span_start
            return {"rewound_count": outcome.rewound_count, "turns_undone": outcome.turns_undone,
                    "target_text": outcome.live_text,
                    "undo_since": undo_span_start(outcome.live_view.get("timestamp"), outcome.prefix)}
