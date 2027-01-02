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
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Mapping, MutableMapping, NamedTuple, Optional, Sequence

from session_rules import turns
from session_rules.turns import ORIGIN

ORIGINS = (
    "human",         # a person typed or said it
    "steer",         # a person, during a running turn
    "client",        # sent by an API client as history; authorship unproven
    "wake",          # internal event that started a turn (or, typed ``gateway_notice``, was handed to a running one)
    "cron",          # a cron job: its prompt, or its delivered report
    "continuation",  # nudge, goal loop, verification or length continuation
    "branch_task",   # instruction given to a branch or child run
    "summary",       # compaction output, any engine
    "context_note",  # todo snapshot, kept objective, route note, branch notice
    "review",        # background review prompt
)
HUMAN = frozenset({"human", "steer"})
# A session's own request, whoever wrote it: an API client's turn, a child run's instruction, a cron job's prompt. The
# stamp does not say whether such a row opens a task (a client also sends handoffs back, a cron report is ``cron`` too),
# so every reader answers for it as for a row without a stamp.
REQUESTS = frozenset({"client", "branch_task", "cron"})
# A row nobody typed can open a turn: the turn works on it, but no reader that names an author takes it for a person's.
OPENERS = frozenset({"wake", "continuation"})
HOSTS = frozenset({"summary", "context_note"})  # what the host put around a request: never sent again with it
_A_PERSONS = HUMAN | {"client"}
_MAY_BE_A_PERSONS = _A_PERSONS | {None}  # the bridge envelope's rule (``agent/fork_ext/bridge_envelope.py``)

# ``display_metadata`` key of a row the host joined from several: ``[[origin or None, uid or None, length], ...]`` in text
# order, the texts joined by a blank line (the layout of ``turns.MERGED_TURN_SPANS``, plus the origin). A part joined to
# the one before it by another number of line feeds (0 or 1) has that number as its fourth entry.
ORIGIN_SPANS = "origin_spans"
JOIN = 2

# The note a gateway resumes a cut turn with (``gateway.run``, a layer above: a test builds the real ones). It points at the
# request before it, except the handoff a session wrote for itself, which names the work.
_RESUME_NOTE_OPENING = "[System note: The previous turn was interrupted by "
_SELF_RESUME = "Resume kind=self"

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

# How a copied report opens (``cron.scheduler_delivery._cron_mirror_message``, the webhook adapter's ``_mirror_delivery``).
_REPORT_OPENINGS = ("[Cron delivery: ", "[Webhook delivery: ")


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


def is_copied_report(row: Mapping[str, Any]) -> bool:
    """Whether a stored user *row* is a cron or webhook report ``gateway.mirror`` copied into a chat. It stores no origin,
    so its opening tells; a row with one, or one the host joined others into, is not only that."""
    return (row.get("role") == "user" and known_origin(row.get(ORIGIN)) is None and not row.get("absorbed_message_uids")
            and ORIGIN_SPANS not in (row.get("display_metadata") or {})
            and turns._content_text_for_contains(row.get("content")).startswith(_REPORT_OPENINGS))


class Part(NamedTuple):
    """One part of a joined text. ``gap``: the line feeds between it and the part before it."""

    origin: Optional[str]
    uid: Optional[str]
    text: str
    gap: int = JOIN


def join_parts(parts: Iterable[Part]) -> str:
    """The text *parts* tile."""
    return "".join(("\n" * part.gap if i else "") + part.text for i, part in enumerate(parts))


def span_list(parts: Iterable[Part]) -> list[list]:
    """The ``ORIGIN_SPANS`` value of *parts*."""
    return [[part.origin, part.uid, len(part.text), *([part.gap] if i and part.gap != JOIN else ())]
            for i, part in enumerate(parts)]


def fit_parts(content: Any, parts: Iterable[Part]) -> Optional[list[Part]]:
    """*parts* as they stand in *content*, in order and with one or two line feeds (or their own gap) between them. What
    the host wrote around them is a part of unknown origin. A part is found by its whole text (a join may have stripped
    it), never by what it looks like; ``None`` when they are not all there or the first could start in two places."""
    wanted = [part for part in parts if part.text.strip()]
    if not isinstance(content, str) or not wanted:
        return None
    first = wanted[0].text.strip()
    starts = [0] if content.startswith((first, wanted[0].text)) else []
    if content.count(first) == 1:
        starts.append(content.index(first))
    for start in starts:
        # Where the parts so far can end -> how they fit there, best form first. A part's own trailing line feed can be
        # the one that joins the next part, so the first form that matches is not always the one that fits.
        ends: dict[int, tuple[Part, ...]] = {start: ()}
        for part in wanted:
            reached: dict[int, tuple[Part, ...]] = {}
            for end, fit in ends.items():
                for form in dict.fromkeys((part.text, part.text.strip())):
                    for gap in dict.fromkeys((part.gap, 1, JOIN)) if fit else (0,):
                        if content.startswith("\n" * gap + form, end):
                            reached.setdefault(end + gap + len(form), (*fit, part._replace(text=form, gap=gap if fit else JOIN)))
            ends = reached
        if not ends or (start == 0 and len(content) not in ends and content.count(first) != 1):
            continue
        end = len(content) if len(content) in ends else next(iter(ends))
        out = list(ends[end])
        if start:
            out = [Part(None, None, content[:start]), out[0]._replace(gap=0), *out[1:]]
        return [*out, Part(None, None, content[end:], 0)] if end < len(content) else out
    return None


def spans_of(msg: Any) -> Optional[list[tuple[Optional[str], Optional[str], int]]]:
    """``(origin, uid, length)`` of each part of a joined row, in text order, or ``None`` when the row records no
    layout or one that does not tile its text."""
    parts = parts_of(msg)
    return None if parts is None else [(part.origin, part.uid, len(part.text)) for part in parts]


def parts_of(msg: Any) -> Optional[list[Part]]:
    """The parts ``spans_of`` measures."""
    metadata = msg.get("display_metadata") if isinstance(msg, Mapping) else None
    spans = metadata.get(ORIGIN_SPANS) if isinstance(metadata, Mapping) else None
    content = msg.get("content") if isinstance(msg, Mapping) else None
    if not (isinstance(content, str) and isinstance(spans, list) and spans):
        return None
    out: list[Part] = []
    end = 0
    for span in spans:
        if not (isinstance(span, (list, tuple)) and len(span) in (3, 4) and (span[1] is None or isinstance(span[1], str))
                and type(span[2]) is int and span[2] >= 0):
            return None
        gap = span[3] if len(span) == 4 and out else JOIN
        if type(gap) is not int or not 0 <= gap <= JOIN:
            return None
        if out:
            if content[end:end + gap] != "\n" * gap:
                return None
            end += gap
        out.append(Part(known_origin(span[0]), span[1], content[end:end + span[2]], gap))
        end += span[2]
    return out if end == len(content) else None


def layout_as_loaded(metadata: dict, content: Any, stored: Any) -> dict:
    """The ``display_metadata`` of a row whose *stored* text was loaded as *content*: a load strips it at both ends, so the
    layout is measured again, or it would not fit any more. As stored unless ``records.message_origin`` is on."""
    if ORIGIN_SPANS not in metadata or content == stored or not switched_on():
        return metadata
    parts = parts_of({"content": stored, "display_metadata": metadata}) or []
    while parts and not parts[0].text.strip():
        parts.pop(0)
    while parts and not parts[-1].text.strip():
        parts.pop()
    if not parts:
        return metadata
    parts[0] = parts[0]._replace(text=parts[0].text.lstrip())
    parts[-1] = parts[-1]._replace(text=parts[-1].text.rstrip())
    return {**metadata, ORIGIN_SPANS: span_list(parts)} if join_parts(parts) == content else metadata


def _picked(parts: list[Part], keep: Callable[[Part], bool]) -> tuple[Part, ...]:
    """The parts of a text that *keep* takes: neighbours keep the line feeds between them, others get a blank line
    (text the host wrote around a part brings its own line feeds, which are not added to it)."""
    out, last = [], None
    for i, part in enumerate(parts):
        if keep(part):
            out.append(part if last == i - 1 else part._replace(
                gap=JOIN, text=part.text.lstrip("\n") if part.gap == 0 else part.text))
            last = i
    return tuple(out)


def request_parts(parts: list[Part]) -> tuple[Part, ...]:
    """The request in a joined text: what may be a person's, and the session's own unless a person's is known. Text of
    unknown origin can be what the host wrote around that request, so it never replaces it."""
    known = any(part.origin in _A_PERSONS for part in parts)
    return _picked(parts, lambda part: part.origin in _MAY_BE_A_PERSONS or (not known and part.origin in REQUESTS))


def without_notes(content: Any, row: Any) -> Any:
    """*content* without the task list a compaction joined to the request, when it is the whole text of the joined *row*.
    Cut where the layout says, never by wording: a list or a label the person quoted stays.

    A row that also holds somebody else's words keeps every note, and so does one whose notes are the labels of a batch
    (``written.claimed`` puts one right above each message): without them a notice reads as typed by the person."""
    parts = parts_of(row)
    if not parts or content != row["content"]:
        return content
    asked = _picked(parts, lambda part: part.origin != "context_note")
    persons = {part.origin in _MAY_BE_A_PERSONS for part in asked}
    labels = any(part.origin == "context_note" and below.gap < JOIN for part, below in zip(parts, parts[1:]))
    return join_parts(asked) if len(persons) == 1 and not labels else content


def _carrier_parts(row: Any) -> Optional[list[Part]]:
    """The parts of a legacy summary row that also holds a live request, split where ``turns._split_turn`` splits it.
    Text behind the summary's end marker is of unknown origin: a request sends context there."""
    text = row.get("content")
    if not isinstance(text, str) or not turns._legacy_summary(row) or turns._split_turn(row)[1] is None:
        return None
    marker = turns._SUMMARY_END_MARKER
    before, delimiter, rest = text.partition(turns._MERGED_SUMMARY_DELIMITER)
    pieces: list[tuple[Optional[str], str]] = []
    if delimiter:  # the request, then the summary
        header = turns._MERGED_PRIOR_CONTEXT_HEADER
        if before.lstrip().startswith(header):
            cut = before.index(header) + len(header)
            pieces.append(("context_note", before[:cut]))
            before = before[cut:]
        pieces += [(None, before), ("context_note", delimiter)]
        text = rest
    summary, end, behind = text.partition(marker)
    pieces += [("summary", summary + end), (None, behind)]
    out: list[Part] = []
    feeds = 0  # at the end of the piece before
    for origin, piece in pieces:
        body = piece.strip("\n")
        if body:
            gap = feeds + len(piece) - len(piece.lstrip("\n"))
            extra = max(gap - JOIN, 0) if out else gap
            out.append(Part(origin, None, "\n" * extra + body, gap - extra if out else JOIN))
            feeds = 0
        feeds += len(piece) - len(piece.rstrip("\n")) if body else len(piece)
    if feeds:
        out[-1] = out[-1]._replace(text=out[-1].text + "\n" * feeds)
    return out


def author_parts(row: Any) -> Optional[list[Part]]:
    """Who wrote *row*, as parts of a text it is folded into; ``None`` when that cannot be told."""
    content = row.get("content")
    if not isinstance(content, str) or not content:
        return None
    if parts := parts_of(row):
        return parts
    if parts := _carrier_parts(row):
        return parts
    if (ORIGIN_SPANS in (row.get("display_metadata") or {}) or turns.MERGED_TURN_PREFIX in row
            or turns.uid_list(row.get(turns.ABSORBED_MESSAGE_UIDS))):
        return None
    if turns._legacy_summary(row):
        return [Part("summary", None, content)]
    return [Part(known_origin(row.get(ORIGIN)), None, content)]


def wire_parts(row: Any, wire: Any) -> Optional[list[Part]]:
    """``author_parts`` of the text a request sends for *row*, which may add context to the stored text; ``None`` when
    they cannot be placed in it. A session's own request (``REQUESTS``) has no origin here: beside a person's row in one
    request it stays a request, as it does alone. What is around the parts belongs to the request, if there is one."""
    parts = author_parts(row)
    if not parts or not isinstance(wire, str) or not wire:
        return None
    asks = any(part.origin in _MAY_BE_A_PERSONS | REQUESTS for part in parts)
    if not any(part.origin in _A_PERSONS for part in parts):
        parts = [part._replace(origin=None) if part.origin in REQUESTS else part for part in parts]
    if len(parts) == 1:
        return [parts[0]._replace(text=wire)]
    if join_parts(parts) == wire:
        return parts
    if found := fit_parts(wire, parts):
        return found if asks else [part._replace(origin=part.origin or "context_note") for part in found]
    return None if asks else [Part(parts[0].origin, None, wire)]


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
_session: Callable[[], str] | None = None  # the session whose turn runs on this thread
# For the mismatch line only: the session whose rows are being read, and its transcript.
_reading: ContextVar[tuple[str, Sequence]] = ContextVar("message_origin_reading", default=("", ()))
_batch_mode: ContextVar[str | None] = ContextVar("message_origin_mode", default=None)
_batch_facts: ContextVar[dict | None] = ContextVar("message_origin_facts", default=None)
# Mismatches already logged. A long-lived process in ``shadow`` adds one per differing row, so it stops at the cap.
_seen: set[tuple] = set()
SEEN_MAX = 20_000
_lock = threading.Lock()


def bind_reader(mode: Callable[..., str], session: Callable[[], str] | None = None) -> None:
    global _mode, _session
    _mode, _session = mode, session or _session


@contextmanager
def reading(rows: Sequence, session: str | None = None):
    """Name what is read inside the block, for the mismatch line: *rows* is the transcript of *session* (``None``: the
    enclosing block's). A row that is not stored yet has only its place in it."""
    token = _reading.set((session or _reading.get()[0], rows))
    try:
        yield
    finally:
        _reading.reset(token)


@contextmanager
def reader_batch(home=None):
    """Read the switch once for one synchronous pass over many rows, and each row's stamp once in it: a lookup per row
    costs more than the row's own work. *home* is the profile whose rows these are; ``None`` keeps the enclosing pass's,
    else the active one. Also a decorator."""
    mode = _batch_mode.get() if home is None else None
    token = _batch_mode.set(mode or (_mode("message_origin", home) if _mode else "off"))
    facts = _batch_facts.set({})
    try:
        yield
    finally:
        _batch_facts.reset(facts)
        _batch_mode.reset(token)


@dataclass(frozen=True)
class Authorship:
    mode: str
    human: bool
    content: Any
    summary: Any
    kinds: frozenset
    parts: tuple[Part, ...] = ()  # of a row with a layout: the ones ``content`` joins

    def choose(self, msg, reader, old, new):
        if self.mode == "on":
            return new
        if old != new:
            stored = msg.get("message_uid") or msg.get("id") or msg.get("_row_id")
            key = (reader, str(stored) if stored else id(msg))
            with _lock:
                if key not in _seen and len(_seen) < SEEN_MAX:
                    _seen.add(key)
                    if len(_seen) == SEEN_MAX:
                        logging.getLogger(__name__).warning(
                            "record_mismatch name=message_origin: %d logged, no more until a restart", SEEN_MAX)
                    session, rows = _reading.get()
                    at = None if stored else next((i for i, row in enumerate(rows, 1) if row is msg), None)
                    logging.getLogger(__name__).warning(
                        "record_mismatch name=message_origin reader=%s session=%s id=%s origin=%s old=%s new=%s", reader,
                        msg.get("session_id") or session or (_session() if _session else "") or "-",
                        stored or (f"row:{at}/{len(rows)}" if at else "-"), msg.get(ORIGIN) or "-", old, new)
        return old


def reader(msg: Any) -> Authorship | None:
    """None delegates to that reader's historical vocabulary (they differ for unstamped rows)."""
    if not isinstance(msg, dict) or msg.get("role") != "user" or _mode is None:
        return None
    mode = _batch_mode.get()
    if mode == "off":
        return None
    cache = _batch_facts.get()
    if cache is None:
        return _read(msg, mode)
    # The row is kept with its answer, so its id stays its own; a caller that rewrote it in place is read again.
    state = (msg, msg.get("content"), msg.get(ORIGIN), msg.get("display_metadata"), msg.get("display_kind"))
    held = cache.get(id(msg))
    if held is None or any(a is not b for a, b in zip(held[0], state)):
        held = cache[id(msg)] = (state, _read(msg, mode))
    return held[1]


def _read(msg: dict, mode: str | None) -> Authorship | None:
    metadata = msg.get("display_metadata")
    layout = isinstance(metadata, Mapping) and ORIGIN_SPANS in metadata
    stored = known_origin(msg.get(ORIGIN))
    content = msg.get("content")
    joined = (layout or turns.MERGED_TURN_PREFIX in msg or turns.uid_list(msg.get(turns.ABSORBED_MESSAGE_UIDS))
              or (stored in (None, "summary", "human") and isinstance(content, str)
                  and (turns._SUMMARY_END_MARKER in content or turns._MERGED_SUMMARY_DELIMITER in content)
                  and turns._legacy_summary(msg)))
    if not joined and stored is None:
        return None
    if mode is None:
        mode = _mode("message_origin") if _mode else "off"
    if mode not in ("on", "shadow"):
        return None
    if parts := parts_of(msg):
        live = request_parts(parts)
        summary = _picked(parts, lambda part: part.origin == "summary")
        return Authorship(mode, bool(live), join_parts(live), join_parts(summary) if summary else None,
                          frozenset(part.origin for part in parts), live)
    if joined:
        # A stale stamp can describe only the first part. Recover a framed request by wording.
        handoff, live = turns._split_turn(msg)
        if live is None:
            # An ask the split leaves out (a refused one) is still in the row: only a bare handoff is no request.
            if stored == "summary" and not layout and handoff is not None and turns._legacy_strip(msg) is None:
                return Authorship(mode, False, content, content, frozenset({"summary"}))
            return None
        if handoff is None:
            rest = turns._without_merged_continuation_marker(content)
            if rest == content:
                return None
            return Authorship(mode, True, rest, None, frozenset({None}))
        return Authorship(mode, True, live["content"], handoff["content"], frozenset({"summary", None}))
    # ``human`` was the default for every gateway event nobody flagged until t_724da288: a row stored then may hold a
    # harness text, so its wording decides.
    if stored in REQUESTS or (stored == "human" and legacy_origin(msg) is not None):
        return None
    kind = origin_of(msg)
    return Authorship(mode, is_human(msg), content, content if kind == "summary" else None, frozenset({kind}))


def switched_on() -> bool:
    """Whether readers here go by the stored origin: for a rule about several rows, which no one row's facts answer."""
    return (_batch_mode.get() or (_mode("message_origin") if _mode else "off")) == "on"


def _points_back(text: Any) -> bool:
    """Whether *text* is only a gateway's resume note: the request its turn works on is the one the restart cut."""
    text = text.strip() if isinstance(text, str) else ""
    return text.startswith(_RESUME_NOTE_OPENING) and text.endswith("]") and _SELF_RESUME not in text


def as_request(msg: dict[str, Any], facts: Authorship) -> Authorship:
    """*facts* for a reader that asks what a turn works on, not who wrote it: the row a wake or a continuation opened a
    turn with reads as a person's would, without a summary or the host's own notes. Any other row keeps *facts*.

    Both stamps are also on rows that join a running turn, and those are no request: a gateway notice has its display
    kind, a nudge one of the wordings or flags ``turns.is_mid_turn_nudge`` knows. Nor is a note that only says to go on
    with the request before it (``_points_back``)."""
    if facts.human or facts.kinds.isdisjoint(OPENERS) or msg.get("display_kind") == turns.GATEWAY_NOTICE_DISPLAY_KIND:
        return facts
    parts = parts_of(msg) or ()
    if "wake" not in facts.kinds:
        texts = [part.text for part in parts if part.origin == "continuation"] or [facts.content]
        # The summary flag of a joined row is about the summary in it, not about the part read here.
        row = {**msg, turns.COMPRESSED_SUMMARY_METADATA_KEY: False} if parts else msg
        if all(_points_back(text) or turns.is_mid_turn_nudge({**row, "content": text}) for text in texts):
            return facts
    asked = _picked(list(parts), lambda part: part.origin not in HOSTS)
    content = join_parts(asked) if parts else facts.content
    if turns._is_blank_user_turn({"role": "user", "content": content}):
        return facts
    return replace(facts, human=True, content=content, parts=asked)


def record_rest(view: dict[str, Any], facts: Authorship) -> dict[str, Any]:
    """*view* is a row that lost its summary: say who wrote what is left, and drop the layout of the whole."""
    origins = {part.origin for part in facts.parts}
    metadata = {k: v for k, v in (view.get("display_metadata") or {}).items() if k != ORIGIN_SPANS}
    view.pop(ORIGIN, None)
    if len(origins) == 1 and None not in origins:
        view[ORIGIN] = origins.pop()
    elif len(origins) > 1 and join_parts(facts.parts) == view.get("content"):
        metadata[ORIGIN_SPANS] = span_list(facts.parts)
    if metadata:
        view["display_metadata"] = metadata
    else:
        view.pop("display_metadata", None)
    return view


def human_answer(msg, name, old):
    facts = reader(msg)
    return facts.choose(msg, name, old, facts.human) if facts else old


@reader_batch()
def human_count(messages, name) -> int:
    """How many rows a person wrote; reader *name*."""
    with reading(messages):
        return sum(human_answer(m, name, m.get("role") == "user") for m in messages)


@reader_batch()
def user_indices(messages: list[dict[str, Any]], retry: bool = False, requests: bool = False) -> list[int]:
    """Indices of the user-originated turns, which undo and rewind count by. *requests*: also those a wake or a
    continuation opened (``as_request``), which /retry counts by. *retry*: these, up to the one /retry sends again.
    An imported background review's prompt is not that one: with the switch off it still counts as a turn, but sent
    again it would lose the stamp that hides it."""
    with reading(messages):
        found = [i for i, m in enumerate(messages) if turns.user_originated_turn_view(m, requests or retry) is not None]
    while retry and found and origin_of(row := messages[found[-1]]) == "review" and not is_human(row):
        found.pop()
    return found
