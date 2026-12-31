"""Who wrote a stored user row: the ``origin`` key of a live message dict and the ``messages.origin`` column.

``role = "user"`` says where a row goes in a request, ``display_kind`` how a transcript shows it; ``origin`` says who
wrote it. The code that creates the row stamps it. It is never read from message text, from a client's request body or
from a plugin hook's return value, and it never reaches a provider. A row without one was stored before the field
existed or by code that does not stamp yet: unknown, and unknown counts as a person's.

Queued input names its author with another vocabulary (``admission_facts.author_kind``, docs/ontology note G1,
section 14). The row its turn stores maps from it so:

    person -> human ("steer" when it joined a running turn)
    wake   -> wake
    goal   -> continuation
    cron   -> cron
    api    -> client
    plugin -> wake
    resume -> continuation

Standard library and ``session_rules.turns`` only: every layer may import this.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Mapping, MutableMapping, Optional

from session_rules import turns
from session_rules.turns import ORIGIN

ORIGINS = (
    "human",         # a person typed or said it
    "steer",         # a person, during a running turn
    "client",        # sent by an API client as history; authorship unproven
    "wake",          # internal event that started a turn
    "cron",          # a cron job: its prompt, or its delivered report
    "continuation",  # nudge, goal loop, verification or length continuation
    "branch_task",   # instruction given to a branch or child run
    "summary",       # compaction output, any engine
    "context_note",  # todo snapshot, kept objective, route note, branch notice
    "review",        # background review prompt
)
HUMAN = frozenset({"human", "steer"})

# ``display_metadata`` key of a row the host joined from several: ``[[origin or None, uid or None, length], ...]`` in text
# order, the texts joined by a blank line (the layout of ``turns.MERGED_TURN_SPANS``, plus the origin).
ORIGIN_SPANS = "origin_spans"

# Exact texts and openings of harness rows stored without an origin. The first match wins, so a narrower opening
# precedes a wider one. These are the entries of the wording lists in ``session_rules.turns``,
# ``agent.conversation_compression_scaffolding``, ``agent.context_compressor``, ``agent.title_generator`` and
# ``hermes_cli.goals.manager``; a layer above this package cannot be imported here, so a test compares them.
_LEGACY_TEXTS = frozenset({
    turns.COMPRESSION_CONTINUATION_USER_CONTENT, turns._LEGACY_COMPRESSION_CONTINUATION_USER_CONTENT,
    turns.MAX_ITERATIONS_SUMMARY_REQUEST, turns._DROPPED_TOOLCALL_NUDGE_CONTENT, turns._EMPTY_TOOL_RESPONSE_NUDGE,
})
_LEGACY_OPENINGS = (
    ("[OUT-OF-BAND", "steer"),
    ("[CONTEXT", "summary"),
    ("[PRIOR CONTEXT", "summary"),
    ("[IMPORTANT: Background", "wake"),
    (turns.HOOK_WAKE_PREFIX, "wake"),
    ("[ASYNC DELEGATION", "wake"),
    ("Cronjob Response:", "cron"),
    ("[Your active task list", "context_note"),
    ("[Planning state preserved", "context_note"),
    ("[Runtime note:", "context_note"),
    ("[System note:", "context_note"),
    ("[SYSTEM]", "context_note"),
    ("[System: The active model for this chat has changed to ", "context_note"),
    ("[System:", "continuation"),
    ("[Continuing toward your standing goal", "continuation"),
    ("[Goal check-in", "continuation"),
)


def known_origin(value: Any) -> Optional[str]:
    """*value* when it is an origin this release knows, else ``None``: how a stored or restored value is read. A value
    a newer release wrote reads as unknown, so a rollback never fails on its rows."""
    return value if isinstance(value, str) and value in ORIGINS else None


def checked_origin(value: Any) -> Optional[str]:
    """*value* for a write: ``None`` or one of ``ORIGINS``; anything else is a ``ValueError``."""
    if value is None or known_origin(value) is not None:
        return value
    raise ValueError(f"unknown message origin {value!r}; one of {', '.join(ORIGINS)}")


def stamp(msg: MutableMapping[str, Any], origin: str) -> None:
    """Record who wrote *msg*. An unknown *origin* is a ``ValueError``; a value already set is never overwritten."""
    if known_origin(origin) is None:
        raise ValueError(f"unknown message origin {origin!r}; one of {', '.join(ORIGINS)}")
    if msg.get(ORIGIN) is None:
        msg[ORIGIN] = origin


def origin_of(msg: Any) -> Optional[str]:
    """The stored origin, else ``legacy_origin(msg)``, else ``None``."""
    stored = known_origin(msg.get(ORIGIN)) if isinstance(msg, Mapping) else None
    return stored if stored is not None else legacy_origin(msg)


def legacy_origin(msg: Any) -> Optional[str]:
    """The one wording check, for a user row stored without an origin: what its opening words say, else ``None``.

    ``None`` too for a row that also holds a person's words: a summary carrier with a live request, or a row the host
    merged others into (its opening proves only its first part)."""
    if not isinstance(msg, Mapping) or msg.get("role") != "user":
        return None
    if turns._legacy_summary(msg):
        return None if turns._split_turn(msg)[1] is not None else "summary"
    if turns.uid_list(msg.get(turns.ABSORBED_MESSAGE_UIDS)) or turns.MERGED_TURN_PREFIX in msg:
        return None
    text = turns._content_text_for_contains(msg.get("content")).strip()
    if text in _LEGACY_TEXTS:
        return "continuation"
    return next((origin for opening, origin in _LEGACY_OPENINGS if text.startswith(opening)), None)


def spans_of(msg: Any) -> Optional[list[tuple[Optional[str], Optional[str], int]]]:
    """``(origin, uid, length)`` of each part of a joined row, in text order, or ``None`` when the row records no
    layout or one that does not tile its text."""
    metadata = msg.get("display_metadata") if isinstance(msg, Mapping) else None
    spans = metadata.get(ORIGIN_SPANS) if isinstance(metadata, Mapping) else None
    content = msg.get("content") if isinstance(msg, Mapping) else None
    if not (isinstance(content, str) and isinstance(spans, list) and spans):
        return None
    out: list[tuple[Optional[str], Optional[str], int]] = []
    end = 0
    for span in spans:
        if not (isinstance(span, (list, tuple)) and len(span) == 3 and (span[1] is None or isinstance(span[1], str))
                and type(span[2]) is int and span[2] >= 0):
            return None
        if out:
            if content[end:end + 2] != "\n\n":
                return None
            end += 2
        end += span[2]
        out.append((known_origin(span[0]), span[1], span[2]))
    return out if end == len(content) else None


def is_human(msg: Any) -> bool:
    """Whether a user row holds a person's words. Unknown counts as human: a person's words are never dropped."""
    if isinstance(msg, Mapping) and msg.get("role") not in (None, "user"):
        return False
    if (spans := spans_of(msg)) is not None:
        return any(origin is None or origin in HUMAN for origin, _uid, _length in spans)
    metadata = msg.get("display_metadata") if isinstance(msg, Mapping) else None
    broken = isinstance(metadata, Mapping) and ORIGIN_SPANS in metadata  # joined, layout lost: read the words
    origin = legacy_origin(msg) if broken else origin_of(msg)
    return origin is None or origin in HUMAN

# Application entry points supply a resolver, never a mode captured from the first profile.
_mode: Callable[..., str] | None = None
_batch_mode: ContextVar[str | None] = ContextVar("message_origin_mode", default=None)
_seen: set[tuple] = set()
_lock = threading.Lock()


def bind_reader(mode: Callable[..., str]) -> None:
    global _mode
    _mode = mode


@contextmanager
def reader_batch(home=None):
    """Read the switch once for one synchronous pass over many rows: a lookup per row costs more than the row's own
    work. *home* is the profile whose rows these are; ``None`` keeps the enclosing pass's, else the active one. Also a
    decorator."""
    mode = _batch_mode.get() if home is None else None
    token = _batch_mode.set(mode or (_mode("message_origin", home) if _mode else "off"))
    try:
        yield
    finally:
        _batch_mode.reset(token)


@dataclass(frozen=True)
class Authorship:
    mode: str
    human: bool
    content: Any
    summary: Any
    kinds: frozenset

    def choose(self, msg, reader, old, new):
        if self.mode == "on":
            return new
        if old != new:
            uid = msg.get("message_uid") or msg.get("id") or msg.get("_row_id") or id(msg)
            key = (reader, str(msg.get("session_id", "")), str(uid))
            with _lock:
                if key not in _seen:
                    _seen.add(key)
                    logging.getLogger(__name__).warning(
                        "record_mismatch name=message_origin reader=%s session=%s id=%s old=%s new=%s",
                        *key, old, new)
        return old


def reader(msg: Any) -> Authorship | None:
    """None delegates to that reader's historical vocabulary (they differ for unstamped rows)."""
    if not isinstance(msg, dict) or msg.get("role") != "user" or _mode is None:
        return None
    mode = _batch_mode.get()
    if mode == "off":
        return None
    metadata = msg.get("display_metadata")
    layout = isinstance(metadata, Mapping) and ORIGIN_SPANS in metadata
    stored = known_origin(msg.get(ORIGIN))
    content = msg.get("content")
    joined = (layout or turns.MERGED_TURN_PREFIX in msg or turns.uid_list(msg.get(turns.ABSORBED_MESSAGE_UIDS))
              or (stored in (None, "summary") and isinstance(content, str)
                  and (turns._SUMMARY_END_MARKER in content or turns._MERGED_SUMMARY_DELIMITER in content)
                  and turns._legacy_summary(msg)))
    if not joined and stored is None:
        return None
    if mode is None:
        mode = _mode("message_origin")
    if mode not in ("on", "shadow"):
        return None
    if spans := spans_of(msg):
        live, summary, start = [], [], 0
        for kind, _, length in spans:
            part = content[start:start + length]
            if kind is None or kind in HUMAN:
                live.append(part)
            elif kind == "summary":
                summary.append(part)
            start += length + 2
        return Authorship(mode, is_human(msg), "\n\n".join(live), "\n\n".join(summary) if summary else None,
                          frozenset(kind for kind, _, _ in spans))
    if joined:
        # A stale stamp can describe only the first part. Recover a framed request by wording.
        handoff, live = turns._split_turn(msg)
        if live is None:
            if stored == "summary" and not layout and handoff is not None:
                return Authorship(mode, False, content, content, frozenset({"summary"}))
            return None
        if handoff is None:
            rest = turns._without_merged_continuation_marker(content)
            if rest == content:
                return None
            return Authorship(mode, True, rest, None, frozenset({None}))
        return Authorship(mode, True, live["content"], handoff["content"], frozenset({"summary", None}))
    kind = origin_of(msg)
    return Authorship(mode, is_human(msg), content, content if kind == "summary" else None, frozenset({kind}))


def human_answer(msg, name, old):
    facts = reader(msg)
    return facts.choose(msg, name, old, facts.human) if facts else old


@reader_batch()
def human_count(messages, name) -> int:
    """How many rows a person wrote; reader *name*."""
    return sum(human_answer(m, name, m.get("role") == "user") for m in messages)


@reader_batch()
def user_indices(messages: list[dict[str, Any]]) -> list[int]:
    """Indices of the user-originated turns, which undo and rewind count by."""
    return [i for i, m in enumerate(messages) if turns.user_originated_turn_view(m) is not None]
