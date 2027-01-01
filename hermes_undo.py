"""Shared half-turn undo/redo core for Hermes sessions.

Concurrency precondition: callers must serialize undo()/redo()/
on_user_message_appended() per session_id. The in-memory ``_states`` dict is
unlocked and undo() does a non-atomic read (get_messages) then write
(rewind_to_message), so two concurrent same-session undos could push spurious
stack entries. This is safe today because every surface serializes per session:
the CLI is a single-thread REPL, the gateway rejects undo/redo while an agent is
running and runs the core synchronously on one event loop, and the TUI rejects
undo while a turn is in flight. Any future surface that drives the core off the
event-loop thread (or adds an ``await`` inside it) must add a per-session lock.
"""

from __future__ import annotations
from collections import OrderedDict
from dataclasses import dataclass, field
import logging
import re
from typing import Any, Dict, List, Optional

from session_rules.origin import reader_batch

logger = logging.getLogger(__name__)


def _is_transient_redo_error(exc: BaseException) -> bool:
    """True for a transient/retryable failure of a redo op's write (a DB
    lock/busy). Mirrors gateway.session._is_transient_db_busy. A non-transient
    failure (schema error, real bug) returns False so the partial is reported as
    non-retryable rather than telling the user to '/redo again' into an infinite
    identical re-fail."""
    import sqlite3

    from persistence.core.errors import TransientStoreError
    if isinstance(exc, TransientStoreError):
        return exc.reason == "busy"
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    return False


@dataclass(frozen=True)
class UndoOp:
    n: int
    rewound_ids: List[int]


@dataclass
class UndoRedoState:
    undo_stack: List[UndoOp] = field(default_factory=list)
    redo_stack: List[UndoOp] = field(default_factory=list)


# Bound the in-memory undo/redo holder so a long-running gateway that touches
# many distinct session_ids doesn't grow _states without limit. The state is
# purely an in-memory redo branch that already does not survive a restart, so
# evicting the least-recently-used session is graceful: a later /redo on an
# evicted session behaves exactly like /redo after a restart (handled in redo()).
_STATE_CAP = 2048
_states: "OrderedDict[str, UndoRedoState]" = OrderedDict()
_session_db: Any = None  # a ``SessionDB`` or anything with its calls (``PersistenceUndoStore``, the CLI's gateway client)


class PersistenceUndoStore:
    """The calls this module makes on ``_session_db``, over a storage interface handle (what the gateway's
    session store holds instead of a ``SessionDB``)."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.rewind_to_message = store.fork.rewind_to_message
        self.restore_ids = store.fork.restore_ids
        self.bump_redo_count = store.fork.bump_redo_count

    def get_messages(self, session_id: str, include_inactive: bool = False) -> List[Dict[str, Any]]:
        from persistence.conversation.messages import TranscriptRead, TranscriptView
        view = TranscriptView.ALL if include_inactive else TranscriptView.ACTIVE
        return [row.as_wire_row() for row in self._store.messages.read_transcript(session_id, TranscriptRead(view=view))]

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        record = self._store.sessions.get(session_id)
        return None if record is None else record.as_session_row()


def _get_db() -> Any:
    """Process default, for single-store surfaces. A caller serving several stores passes ``db=``."""
    global _session_db
    if _session_db is None:
        from persistence_assembly import open_persistence, profile_scope
        _session_db = PersistenceUndoStore(open_persistence(profile_scope()))
    return _session_db


def get_state(session_id: str) -> UndoRedoState:
    state = _states.get(session_id)
    if state is None:
        state = UndoRedoState()
        _states[session_id] = state
        # Evict the least-recently-used entries beyond the cap.
        while len(_states) > _STATE_CAP:
            _states.popitem(last=False)
    else:
        # Refresh recency on access (LRU).
        _states.move_to_end(session_id)
    return state


def clear_state(session_id: Optional[str] = None) -> None:
    """Test/helper reset for the in-memory undo/redo holder."""
    if session_id is None:
        _states.clear()
    else:
        _states.pop(session_id, None)


def _party(role: Any) -> str:
    if role == "user":
        return "user"
    if role in {"assistant", "tool"}:
        return "assistant"
    return "other"


def _is_user_originated(msg: Dict[str, Any]) -> bool:
    """True when a user-role row is a real human turn, not a timeline marker.

    Synthetic bookkeeping rows are persisted with ``role="user"`` and a
    ``display_kind`` (``model_switch``, ``async_delegation_complete``,
    compaction handoffs, …). Counting them as half-turn boundaries makes
    ``/undo`` retire a marker instead of the last real exchange (#80622).

    Parity 2026-08-29: upstream fixed this in its in-memory truncation path
    via ``user_originated_turn_view``. The fork's undo is DB-backed and
    shares this core, so the same rule has to live at this choke point —
    both ``compute_half_turn_target`` callers inherit it here. Falls back to
    a plain ``display_kind`` check if the compressor import is unavailable.
    """
    if msg.get("role") != "user":
        return False
    try:
        from agent.context_compressor import user_originated_turn_view

        return user_originated_turn_view(msg) is not None
    except Exception:  # pragma: no cover - defensive import guard
        return not msg.get("display_kind")


def _boundary_party(msg: Dict[str, Any]) -> str:
    """Half-turn party for boundary detection, marker rows excluded."""
    party = _party(msg.get("role"))
    if party == "user" and not _is_user_originated(msg):
        return "other"
    return party


def compute_half_turn_target(
    active_messages: List[Dict[str, Any]], n: int
) -> Optional[int]:
    """Return the inclusive id target for undoing ``n`` half-turns.

    Consecutive rows with the same party form one half-turn. ``other`` rows
    participate in boundary detection but are never counted or returned.
    """
    if n < 1:
        n = 1

    group_starts = _half_turn_group_starts(active_messages)
    if not group_starts:
        return None

    target_index = max(0, len(group_starts) - n)
    return group_starts[target_index]


def _half_turn_group_starts(active_messages: List[Dict[str, Any]]) -> List[int]:
    """Return the first-row id of every countable half-turn group, in order."""
    group_starts: List[int] = []
    current_party: Optional[str] = None
    current_start: Optional[int] = None

    for msg in active_messages:
        msg_party = _boundary_party(msg)
        if current_party is None or msg_party != current_party:
            if current_party != "other" and current_start is not None:
                group_starts.append(current_start)
            current_party = msg_party
            current_start = msg.get("id")

    if current_party != "other" and current_start is not None:
        group_starts.append(current_start)

    return group_starts


def _new_tail(messages: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not messages:
        return None
    return max(messages, key=lambda m: m["id"])


def _tail_before_target(
    active_messages: List[Dict[str, Any]], target_id: int
) -> Optional[Dict[str, Any]]:
    before = [m for m in active_messages if m["id"] < target_id]
    return _new_tail(before)


def _prefill_from_tail(tail: Optional[Dict[str, Any]]) -> Optional[str]:
    if tail and tail.get("role") == "user" and isinstance(tail.get("content"), str):
        # parity 2026-08-30: a surviving composite compaction carrier (hidden
        # handoff summary + live ask in one user row) must prefill ONLY the
        # live ask — never the raw carrier with its hidden preamble. Rewind
        # semantics are untouched (half-turn; the carrier row stays active,
        # RESOLUTION-LEDGER rows 96-98); this only sanitizes the prefill text.
        try:
            from agent.context_compressor import (
                is_compaction_summary_message,
                user_originated_turn_view,
            )

            from session_rules.origin import reader
            facts = reader(tail)
            if is_compaction_summary_message(tail) or (facts and facts.mode == "on"):
                live = user_originated_turn_view(tail)
                if isinstance(live, dict):
                    live_content = live.get("content")
                    if isinstance(live_content, str) and live_content.strip():
                        return live_content
                return None
        except Exception:  # pragma: no cover - defensive import guard
            pass
        return tail["content"]
    return None


def _content_to_text(content: Any) -> str:
    """Flatten message content (str or content-part list) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        return "\n".join(t for t in parts if t)
    return ""


# Gateway-injected context that prefixes the stored user row but that the user
# never typed (see gateway/run.py): the Discord "Triggering message id" marker
# and the "Replying to" pointers. They are pure plumbing, yet at 100+ chars they
# consumed the ENTIRE /undo·/redo "↦ Now at" preview window — so every landing
# looked identical and told the user nothing about WHERE they landed. Strip any
# run of these leading bracket blocks before building a preview.
_INJECTED_PREFIX_RE = re.compile(
    r"^\s*\[(?:Triggering message id:|Replying to)[^\]]*\]\s*"
)


def _strip_injected_markers(text: str) -> str:
    """Remove leading gateway-injected marker blocks from a preview string.

    Best-effort and preview-only: iterates so a message carrying BOTH a
    Triggering marker and a Replying pointer is fully cleaned, and leaves the
    text untouched once no known marker leads it.
    """
    prev = None
    while text != prev:
        prev = text
        text = _INJECTED_PREFIX_RE.sub("", text, count=1)
    return text


def _preview_text(text: str, max_len: int) -> str:
    """Collapse whitespace and trim to a short, sentence-aware preview."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_len:
        return collapsed
    window = collapsed[:max_len]
    # Prefer cutting at the first sentence boundary that lands past the halfway
    # point of the window, so a short leading sentence reads cleanly and we
    # don't return a one-word stub.
    best = -1
    for mark in (". ", "! ", "? "):
        idx = window.find(mark)
        if idx >= max_len // 2:
            best = max(best, idx + 1)
    if best > 0:
        return window[:best].rstrip()
    return window.rstrip() + "…"


def tail_preview(session_id: str, max_len: int = 240, *, db: Any = None) -> Dict[str, Any]:
    """Describe the CURRENT active tail of a session for at-a-glance confirmation.

    Returns ``{"role": <role|None>, "preview": <str|None>, "empty": <bool>,
    "error": <bool>}``. ``preview`` is ``None`` when the tail carries no text
    (e.g. a tool-call-only assistant row); callers should then fall back to
    naming the role. ``error`` is ``True`` when the tail could not be read at
    all (a transient DB failure) — distinct from ``empty`` (the transcript is
    genuinely at the start): callers should OMIT the confirmation suffix on
    ``error`` rather than tell the user the thread is empty. Note that a
    half-turn is a *transcript* row (one party's run), not a platform display
    bubble — a long assistant reply that a chat platform splits into several
    messages is a single tail row here.
    """
    db = _get_db() if db is None else db
    try:
        msgs = db.get_messages(session_id, include_inactive=False)
    except Exception:
        # Distinct from empty: the read FAILED, we don't know the tail. The
        # primary undo/redo already succeeded, so the caller should drop the
        # suffix, NOT claim the thread is empty.
        return {"role": None, "preview": None, "empty": False, "error": True}
    tail = _new_tail(msgs)
    if tail is None:
        return {"role": None, "preview": None, "empty": True, "error": False}
    text = _strip_injected_markers(_content_to_text(tail.get("content")))
    preview = _preview_text(text, max_len) if text else None
    return {
        "role": tail.get("role") or "message",
        "preview": preview or None,
        "empty": False,
        "error": False,
    }


@reader_batch()
def plan_undo(
    msgs: list[dict[str, Any]], n: int
) -> tuple[Optional[int], Optional[dict[str, Any]], bool]:
    """Where undoing ``n`` half-turns of the active ``msgs`` cuts.

    Returns ``(target_id, target_row, preserve_handoff)``; ``target_id`` is None
    when there is nothing to undo. Shared by :func:`undo` and the gateway's
    ``session.mutate rewind`` with ``half_turns``.
    """
    target_id = compute_half_turn_target(msgs, n)
    if target_id is None:
        return None, None, False

    tail = _tail_before_target(msgs, target_id)
    if (
        tail is not None
        and tail.get("role") == "user"
        and not isinstance(tail.get("content"), str)
    ):
        target_id = tail["id"]

    # Composite compaction carriers (hidden handoff summary + real live ask in
    # one user row) must not lose their scaffold on rewind: rewind_to_message
    # can archive the original row and insert the canonical hidden handoff as
    # the new head inside the same transaction (upstream carrier-rewind
    # contract; tests/tui_gateway/test_composite_carrier_rewind.py).
    target_row = None
    preserve_handoff = False
    try:
        from agent.context_compressor import is_compaction_summary_message

        target_row = next((m for m in msgs if m.get("id") == target_id), None)
        preserve_handoff = (
            target_row is not None
            and target_row.get("role") == "user"
            and is_compaction_summary_message(target_row)
        )
    except Exception:  # pragma: no cover - defensive import guard
        preserve_handoff = False
    return target_id, target_row, preserve_handoff


def undo(session_id: str, n: int, *, db: Any = None) -> Dict[str, Any]:
    db = _get_db() if db is None else db
    state = get_state(session_id)
    msgs = db.get_messages(session_id, include_inactive=False)
    target_id, target_row, preserve_handoff = plan_undo(msgs, n)
    if target_id is None:
        # Genuine empty: no half-turn boundary to rewind to. Carry diagnostics
        # so the caller's breadcrumb can record WHAT was seen (B2/RC2) — the
        # flagship "said nothing but rows existed" case needs active-count+target.
        return {
            "rewound_ids": [],
            "prefill_text": None,
            "message": "nothing to undo",
            "active_count": len(msgs),
            "target_id": None,
        }

    result = db.rewind_to_message(
        session_id,
        target_id,
        require_user_role=False,
        preserve_compaction_handoff=preserve_handoff,
    )
    rewound_ids = list(result.get("rewound_ids", []))
    if not rewound_ids:
        # Nothing was actually deactivated (degenerate/raced rewind). Don't push
        # an empty op or clobber a pending redo — match the None-path contract of
        # touching neither stack. Carry diagnostics (B2/RC2): a computed target
        # that deactivated 0 rows is exactly the "rows existed but undo did
        # nothing" signature.
        return {
            "rewound_ids": [],
            "prefill_text": None,
            "message": "nothing to undo",
            "active_count": len(msgs),
            "target_id": target_id,
        }
    state.undo_stack.append(UndoOp(n=n, rewound_ids=rewound_ids))
    state.redo_stack.clear()

    # 🔴 The rewind has COMMITTED (rewound_ids non-empty). This trailing prefill
    # read must fail SOFT — a raise here would unwind into rewind_session as
    # "error/nothing changed" for a rewind that DID happen (double-undo on retry).
    try:
        if preserve_handoff and target_row is not None:
            # Composite carrier (upstream carrier-rewind contract, parity
            # 2026-08-30): the scaffold stays at the history head; the prefill
            # must be ONLY the live ask the user actually typed — never the
            # hidden handoff text the new tail now carries.
            from agent.context_compressor import user_originated_turn_view

            _live = user_originated_turn_view(target_row)
            _live_content = _live.get("content") if isinstance(_live, dict) else None
            prefill = (
                _content_to_text(_live_content).strip() or None
                if _live_content is not None
                else None
            )
        else:
            active_after = db.get_messages(session_id, include_inactive=False)
            prefill = _prefill_from_tail(_new_tail(active_after))
    except Exception as exc:
        logger.warning(
            "undo: post-commit prefill read failed for %s "
            "(rewind already committed): %r", session_id, exc,
        )
        prefill = None
    return {
        "rewound_ids": rewound_ids,
        "prefill_text": prefill,
        # Half-turns actually rewound: compute_half_turn_target clamps a
        # request larger than the history to "rewind everything", so report
        # the clamped count, never the requested one.
        "half_turns": min(max(n, 1), len(_half_turn_group_starts(msgs))),
    }


def redo(session_id: str, m: int, *, db: Any = None) -> Dict[str, Any]:
    db = _get_db() if db is None else db
    state = get_state(session_id)
    if m <= 0:
        return {
            "reactivated_count": 0,
            "new_tail_id": None,
            "prefill_text": None,
            "ops_redone": 0,
            "message": "nothing to redo",
        }

    k = min(m, len(state.undo_stack))
    if k == 0:
        session = db.get_session(session_id) or {}
        message = "nothing to redo"
        if (session.get("rewind_count") or 0) > 0:
            message = "nothing to redo (redo history doesn't survive a restart)"
        return {
            "reactivated_count": 0,
            "new_tail_id": None,
            "prefill_text": None,
            "ops_redone": 0,
            "message": message,
        }

    reactivated_total = 0
    ops_redone = 0
    transcript_changed = False
    transient_partial = False
    partial_hard_error = False
    for _ in range(k):
        op = state.undo_stack.pop()
        try:
            reactivated = db.restore_ids(session_id, op.rewound_ids)
        except Exception as exc:
            # 🔴 A write for THIS op raised. redo() does one DB write PER op,
            # so if an EARLIER op already committed, its rows are live in the DB —
            # we must NOT let the exception unwind into restore_session as
            # "nothing changed" (that would desync the screen and let a retry
            # double-redo the earlier ops). Push the FAILED op back onto the stack
            # (it did NOT commit, so it stays recoverable) and, if prior ops did
            # real work, return the honest partial WITHOUT clearing the stack.
            # If nothing committed yet (first op failed), re-raise so the caller's
            # classifier reports busy/error.
            #
            # 🔴 Classify HERE too (not just at the top-level classifier): a
            # transient lock → "run /redo again" (retryable); a real bug → a
            # partial that must NOT promise retry (retrying re-fails identically,
            # an infinite loop). See _is_transient_redo_error.
            state.undo_stack.append(op)
            if reactivated_total > 0:
                if _is_transient_redo_error(exc):
                    transient_partial = True
                else:
                    partial_hard_error = True
                    logger.error(
                        "redo: op failed with a non-transient error after %s row(s) "
                        "already reactivated for %s (partial, not retryable): %r",
                        reactivated_total, session_id, exc, exc_info=True,
                    )
                break
            raise
        if reactivated == 0 and op.rewound_ids:
            # NONE of this op's rows could be restored — the transcript was
            # rewritten out from under the stack (/compress, /retry, and any
            # other replace_messages flow hard-delete + renumber rows). The redo
            # branch is dead from here on, so stop and discard the rest of the
            # stack rather than raising: redo across a transcript rewrite is
            # impossible, same as redo after a restart.
            #
            # Crucially, do NOT throw away progress from EARLIER ops in this same
            # /redo. If we already reactivated rows (reactivated_total > 0), those
            # rows are live in the DB now; returning reactivated_count:0 here
            # would make the caller skip its history reload (screen/DB desync)
            # and leave redo_count un-bumped despite real work. Break and report
            # the partial result honestly instead.
            transcript_changed = True
            break
        if reactivated != len(op.rewound_ids):
            # PARTIAL restore of a SINGLE op — some rows came back, some didn't.
            # This is a genuine desync (not a clean transcript rewrite), so fail
            # loud to surface latent corruption rather than silently half-redoing.
            raise RuntimeError(
                "redo invariant violated: restored "
                f"{reactivated} of {len(op.rewound_ids)} rewound rows"
            )
        reactivated_total += reactivated
        ops_redone += 1
        state.redo_stack.append(op)

    if transcript_changed:
        # The remaining (older) ops can't be redone across the rewrite — drop them.
        state.undo_stack.clear()
        if reactivated_total == 0:
            # No work done at all → pure no-op; leave redo_count untouched and
            # clear the now-meaningless redo history too.
            state.redo_stack.clear()
            return {
                "reactivated_count": 0,
                "new_tail_id": None,
                "prefill_text": None,
                "ops_redone": 0,
                "message": "nothing to redo (transcript changed since undo)",
            }
        # else: earlier ops did real work — fall through to commit + report it.

    # Counter asymmetry is intentional: rewind_count increments per low-level
    # rewind_to_message call; redo_count increments once per /redo command that
    # did real work (regardless of M).
    # 🔴 By here the reactivation writes have COMMITTED. These trailing ops
    # (counter bump + tail read) must fail SOFT — a raise here would unwind into
    # restore_session as "nothing changed" for a redo that DID happen (double-redo
    # on retry). The reactivated rows are durable; the counter/tail are cosmetic.
    try:
        db.bump_redo_count(session_id)
    except Exception as exc:
        logger.warning(
            "redo: post-commit redo_count bump failed for %s "
            "(reactivation already committed): %r", session_id, exc,
        )

    try:
        active_after = db.get_messages(session_id, include_inactive=False)
        tail = _new_tail(active_after)
        new_tail_id = tail["id"] if tail else None
    except Exception as exc:
        logger.warning(
            "redo: post-commit tail read failed for %s "
            "(reactivation already committed): %r", session_id, exc,
        )
        new_tail_id = None
    result: Dict[str, Any] = {
        "reactivated_count": reactivated_total,
        "new_tail_id": new_tail_id,
        "prefill_text": None,
        # Undo ops actually redone (<= the requested M: clamped to the undo
        # stack depth and cut short by a partial). Callers render THIS count.
        "ops_redone": ops_redone,
    }
    if transcript_changed:
        result["partial"] = True
        result["partial_retryable"] = False  # transcript rewrite: the rest can't be redone
        result["message"] = (
            f"redid {ops_redone} operation(s); the rest can't be redone "
            "(transcript changed since undo)"
        )
    elif transient_partial:
        # Earlier ops committed; a later op hit a TRANSIENT error and was pushed
        # back onto the stack (recoverable). Report the partial honestly and flag
        # it retryable so the caller can tell the user "the rest can be retried".
        result["partial"] = True
        result["partial_retryable"] = True
        result["message"] = (
            f"redid {ops_redone} operation(s); the rest hit a transient error — "
            "run /redo again to continue"
        )
    elif partial_hard_error:
        # Earlier ops committed; a later op hit a NON-transient error (a real
        # bug). The failed op is on the stack but retrying would re-fail
        # identically — do NOT promise retryability. Report the partial + that
        # the rest failed and was logged (RC1: don't mislabel a bug as transient).
        result["partial"] = True
        result["partial_retryable"] = False
        result["message"] = (
            f"redid {ops_redone} operation(s); the rest hit an error and was "
            "logged (not retryable)"
        )
    return result


def on_user_message_appended(session_id: str) -> None:
    """Invalidate the redo branch when a new user message is appended.

    Mirrors a text editor: once you type after undoing, the previously-undone
    content can no longer be redone. ``redo()`` consumes ``undo_stack`` (the
    pending-redoable ops), so that is the stack that must be cleared here;
    ``redo_stack`` (the already-redone history) is cleared too so a fresh
    message starts from a clean slate.
    """
    state = get_state(session_id)
    state.undo_stack.clear()
    state.redo_stack.clear()
