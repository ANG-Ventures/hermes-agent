"""Gateway response filtering helpers.

These decide whether a completed agent turn should be delivered to the chat,
not what should be persisted in conversation history.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from agent.turn_explainers import TurnExplainersMixin

# Only these machinery kinds may vanish on a bare silence marker.
from session_rules.display_kinds import (
    INTERNAL_NOTIFICATION_DISPLAY_KIND,
    MACHINERY_DISPLAY_KINDS,
    PRODUCER_NOTICE_DISPLAY_KINDS,
)

logger = logging.getLogger(__name__)

# Canonical model-emitted control token for intentional silence (fork).
SILENT_REPLY_TOKEN = "NO_REPLY"
# Exact whole-response markers meaning "the agent intentionally chose not to
# reply". Keep small and explicit; arbitrary empty output remains an
# error/empty-response path, not silence. A lane that does not think in English
# translates the sentinel rather than dropping it, and the whole control token
# then reaches the user as content, so the translated forms are carried here
# too. zh-Hans is the only non-English locale this project ships documentation
# for, which is where the list stops.
LIVE_GATEWAY_SILENT_MARKERS = frozenset({
    "[SILENT]", "SILENT", "NO_REPLY", "NO REPLY",
    "[静默]", "静默", "[沉默]", "沉默",
    # Not a rendering of the sentinel word: a cron lane drifted to this label
    # (``[审核]``, "reviewed/audited") as its whole response and the token reached
    # the user's chat as content. A lone bracketed label IS the sentinel's shape,
    # so the observed drift is carried too — same whole-response rule as above.
    "[审核]", "审核",
})

# Bracketed markers drive the autonomous lane's prefix rule ("[SILENT] nothing
# new this tick"). Derived from the set above so a new marker cannot be added to
# one rule and forgotten in the other.
_BRACKETED_SILENCE_MARKERS = tuple(
    sorted(m for m in LIVE_GATEWAY_SILENT_MARKERS if m.startswith("["))
)

# Loop exit the agent stamps when a machinery turn ends with the model adding nothing
# (agent/turn_empty_response.py NOTIFICATION_NO_REPLY_EXIT mirrors this; agent/ cannot import gateway/).
NOTIFICATION_NO_REPLY_EXIT = "notification_no_reply"
# What a gateway producer's card may name (a liveness tick names internal_notification for its CLI
# receipt). Closed, and kept apart from the silence set above so a kind added there never becomes
# nameable; never a client-chosen presentation such as ``hidden``.
PRODUCER_CARD_KINDS = frozenset({INTERNAL_NOTIFICATION_DISPLAY_KIND, *PRODUCER_NOTICE_DISPLAY_KINDS, "plugin_card"})

# Longer than any marker could plausibly be, even with stray punctuation.
_MARKER_LENGTH_CAP = 64


def storage_failure_reply(result: dict, reason: str, error: str) -> str:
    """Chat copy for a turn whose session storage failed. Once a tool may have run (the agent's structured
    ``tools_may_have_run``, never parsed from ``error``) the copy asks the user to check before repeating
    anything instead of the plain resend advice."""
    if result.get("tools_may_have_run") is True:
        return TurnExplainersMixin._format_turn_completion_explanation(
            "session_persistence_failed", reason.partition(":")[2] or None, tools_may_have_run=True)
    if reason.endswith(":disk") or "disk" in error:
        return t("gateway.errors.session_storage_unavailable_disk")
    return t("gateway.errors.session_storage_unavailable")


def _strip_format_characters(text: str) -> str:
    """Drop Unicode *format* characters (category ``Cf``): zero-width space/joiners,
    BOM, bidi marks, soft hyphen.

    ``str.split()`` only breaks on whitespace, and ``Cf`` is not whitespace
    (``"\\u200b".isspace()`` is False), so an invisible character a model pastes
    into the sentinel survived canonicalization: ``[\\u200bSILENT]`` stopped
    matching and the whole control token was delivered to the chat as content.
    Only ``Cf`` is dropped — a whitespace or punctuation character still fails the
    match, and a response left empty by this is the empty-response path, not silence.
    """
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _strip_bracket_padding(text: str) -> str:
    """Drop whitespace hugging the *inside* of square brackets: ``[ SILENT ]`` -> ``[SILENT]``.

    Collapsing runs of whitespace (below) keeps the single space a model writes between the
    bracket and the token, so ``[ SILENT ]``, ``[SILENT ]`` and ``[ SILENT]`` canonicalized to
    themselves, matched no marker, and the whole control token was delivered as content
    (job 8bf097dcd9d2, 2026-10-10, hex ``5b2053494c454e54205d``). Padding is a rendering
    artifact of the token, not prose, so it goes — but only the whitespace directly inside the
    brackets: the space between a marker and the note after it (``[SILENT] nothing new``) and
    any bracketed word that is not a marker are untouched, so prose stays prose.
    """
    return re.sub(r"\s+\]", "]", re.sub(r"\[\s+", "[", text))


def _canonical_silence_candidate(text: str) -> str:
    return _strip_bracket_padding(" ".join(_strip_format_characters(text).strip().upper().split()))


def _is_edge_punctuation(ch: str) -> bool:
    # Square brackets stay structural so malformed ``[SILENT`` cannot become ``SILENT``.
    return ch not in "[]" and unicodedata.category(ch).startswith("P")


def _strip_edge_silence_punctuation(text: str) -> str:
    """Strip stray edge punctuation (``.NO_REPLY``, ``*NO_REPLY*``) without erasing marker structure."""
    start, end = 0, len(text)
    while start < end and _is_edge_punctuation(text[start]):
        start += 1
    while end > start and _is_edge_punctuation(text[end - 1]):
        end -= 1
    return text[start:end].strip()


def _canonical_silence_candidates(text: Any) -> tuple[str, ...]:
    """Canonical forms of a short marker-sized response; ``()`` when not a candidate at all."""
    stripped = text.strip() if isinstance(text, str) else ""
    if not 0 < len(stripped) <= _MARKER_LENGTH_CAP:
        return ()
    depunctuated = _strip_edge_silence_punctuation(stripped)
    forms = (stripped,) if depunctuated == stripped else (stripped, depunctuated)
    return tuple(_canonical_silence_candidate(f) for f in forms)


def is_intentional_silence_response(response: Any) -> bool:
    """True only when ``response`` is exactly a silence marker.

    Prose that merely mentions ``NO_REPLY`` must be delivered normally. A blank
    response is not silence either — that is the empty-response failure path.
    """
    return any(c in LIVE_GATEWAY_SILENT_MARKERS for c in _canonical_silence_candidates(response))


def _is_marker_line(line: str) -> bool:
    """A line (or whole value) that is a silence token: bare, code-spanned, or fenced."""
    return is_intentional_silence_response(line) or is_intentional_silence_response(_strip_code_wrap(line))


def _opens_with_bracketed_marker(stripped: str) -> bool:
    """A bracketed marker, bare or in a leading inline code span, opens the reply."""
    return _canonical_silence_candidate(_strip_leading_code_span(stripped)).startswith(_BRACKETED_SILENCE_MARKERS)


def _split_trailing_line(text: str) -> tuple[str, str]:
    """``(head, last line)`` of ``text`` with trailing blank space ignored; head is ``""`` when
    there is only one line."""
    head, _, tail = text.rstrip().rpartition("\n")
    return head.rstrip(), tail


def ends_with_partial_silence_marker(text: Any) -> bool:
    """True while a streamed reply's last line could still become a trailing silence marker
    (``"answer\\n\\nNO_RE"``), so a stream preview never shows a marker it later retracts."""
    if not isinstance(text, str):
        return False
    head, tail = _split_trailing_line(text)
    return bool(head.strip()) and is_partial_silence_marker(tail)


class SilenceMarkerStreamHold:
    """Delta gate for a live reply stream that may be, or end in, a silence marker.

    :meth:`feed` returns the part of the reply that is safe to show (or speak) now: nothing
    while the whole reply could still become a bare marker, everything but the last line while
    that line could still become a closing one. :meth:`finish` releases what the completed reply
    delivers, so a held line that never became a marker (``"NO problem"``) still arrives in full.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._sent = 0

    def feed(self, delta: str) -> str:
        buf = self._buf = self._buf + delta
        if is_partial_silence_marker(buf):
            return ""
        if ends_with_partial_silence_marker(buf):
            # Repeated closing tokens all go at the end, so none of them is shown meanwhile.
            return self._release(len(strip_trailing_silence_marker(_split_trailing_line(buf)[0])))
        return self._release(len(buf))

    def finish(self) -> str:
        if is_intentional_silence_response(self._buf):
            return ""
        return self._release(len(strip_trailing_silence_marker(self._buf)))

    def _release(self, upto: int) -> str:
        if upto <= self._sent:
            return ""
        out, self._sent = self._buf[self._sent:upto], upto
        return out


def _strip_code_wrap(text: str) -> str:
    """Peel a whole-value markdown code fence, then symmetric inline backtick runs."""
    t = text.strip()
    if t.startswith("```") and t.endswith("```") and len(t) >= 6:
        inner = t[3:-3]
        # Everything up to the first newline is the fence info string (```, ```text, ...).
        if "\n" in inner:
            inner = inner.split("\n", 1)[1]
        t = inner.strip()
    while len(t) >= 2 and t[0] == "`" and t[-1] == "`":
        t = t.strip("`").strip()
    return t


def _strip_leading_code_span(text: str) -> str:
    """Content of a leading inline code span (any backtick-run length), e.g. the
    `[SILENT]` in "`[SILENT]` note"; ``text`` unchanged when there is none. A span that crosses
    a line is a fenced block, not an inline marker, so a code block opening with the marker is
    content."""
    if not text.startswith("`"):
        return text
    run = len(text) - len(text.lstrip("`"))
    close = text.find("`" * run, run)
    return text[run:close].strip() if close != -1 and "\n" not in text[run:close] else text


# One bracketed token and nothing else: ``[`` + any non-space run + optional ``]``. Anything with
# a second word fails this shape, so a damaged marker followed by prose is always delivered.
_DAMAGED_MARKER_SHAPE = re.compile(r"\[\s*([^\s\[\]]*)\s*(\]?)")
_SILENT_LETTERS = "silent"


def _within_one_edit(a: str, b: str) -> bool:
    """Optimal-string-alignment distance <= 1: one dropped, extra, replaced or swapped letter."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diffs = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        return len(diffs) <= 1 or (
            len(diffs) == 2 and diffs[1] == diffs[0] + 1
            and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]
        )
    short, long = sorted((a, b), key=len)
    return any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def _is_damaged_silent_marker(text: str) -> bool:
    """A whole reply that is ``[SILENT]`` damaged in transit or by the model's own typing.

    Replaying 265 real cron replies (PR #158289 thread) found ``[`` (a provider cut-off),
    ``[SLENT]``, ``[SLIENT]``, ``[ SILENT ]`` and ``[<U+200B>SILENT]`` all delivered to the
    user's chat as the whole message. After invisible characters, NFKC, case, code wrapping and
    edge emphasis are removed, the reply is silence iff it is one bracketed token whose letters
    are within one edit of ``silent`` (closing bracket optional), or an unclosed truncation of
    the marker (``[``, ``[S``, ``[SIL``). ``[URGENT]``, ``[SILVER]`` and ``[SLENT] extra words``
    are not that shape and are delivered.
    """
    form = unicodedata.normalize("NFKC", _strip_format_characters(text)).casefold()
    form = _strip_edge_silence_punctuation(_strip_code_wrap(form))
    if len(form) > _MARKER_LENGTH_CAP or not (shape := _DAMAGED_MARKER_SHAPE.fullmatch(form)):
        return False
    letters, closed = shape.groups()
    truncated = not closed and _SILENT_LETTERS.startswith(letters)
    return truncated or _within_one_edit(letters, _SILENT_LETTERS)


def is_autonomous_silence_response(response: Any) -> bool:
    """Loose silence matcher for autonomous lanes (cron, webhook).

    Models reliably bracket ``[SILENT]`` with a short note, so unlike the
    interactive EXACT rule this also suppresses when a marker sits on its own
    first/last line or the bracketed sentinel opens the response (``[SILENT] No
    changes detected``).  A token buried mid-sentence is still delivered, and so
    is anything with more than one token; a whole reply that is a damaged
    ``[SILENT]`` (:func:`_is_damaged_silent_marker`) is silence.
    Shares :data:`LIVE_GATEWAY_SILENT_MARKERS` so the two sets cannot drift.
    """
    stripped = _strip_format_characters(response).strip() if isinstance(response, str) else ""
    if not stripped:
        return False

    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    # Models often wrap the literal marker in code formatting (`[SILENT]`, a fenced block);
    # only symmetric whole-value / own-line wrapping is peeled, so a mid-body mention still delivers.
    candidates = (stripped, lines[0], lines[-1])
    # Bracketed form only for the prefix rule, so a bare "Silent retry succeeded" is NOT swallowed.
    # Same de-punctuating forms as the interactive rule, so ``【静默】`` / ``静默。`` cannot
    # be suppressed in chat yet delivered by cron.
    return (
        _opens_with_bracketed_marker(stripped)
        or _is_damaged_silent_marker(stripped)
        or any(_is_marker_line(c) for c in candidates)
    )


# Internal turns: a marker on its own first/last line silences the reply only when what is left
# is a short note ("Already reported.") — at most this many words on one line.  Agents write
# "<summary>\n\nNO_REPLY" meaning "post this, no answer needed"; under the loose rule the summary
# vanished (555 replies / 24k words in 7 days, t_bb4059d2).  0 restores the loose rule.
SHORT_NOTE_WORDS = 12
SHORT_NOTE_WORDS_CONFIG_KEY = "internal_silence_short_note_words"  # under ``display:``

def internal_short_note_words(user_config: Any) -> int:
    """``display.internal_silence_short_note_words`` from a raw user config; default when unset/invalid."""
    display = user_config.get("display") if isinstance(user_config, dict) else None
    raw = display.get(SHORT_NOTE_WORDS_CONFIG_KEY) if isinstance(display, dict) else None
    if raw is None or isinstance(raw, bool):
        return SHORT_NOTE_WORDS
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return SHORT_NOTE_WORDS


def _configured_short_note_words() -> int:
    from gateway.run import _load_gateway_config  # profile-aware gateway home
    return internal_short_note_words(_load_gateway_config())


def _drop_edge_marker_lines(lines: list[str]) -> list[str]:
    """``lines`` without the blank/marker lines at either end."""
    start, end = 0, len(lines)
    while start < end and (not lines[start].strip() or _is_marker_line(lines[start])):
        start += 1
    while end > start and (not lines[end - 1].strip() or _is_marker_line(lines[end - 1])):
        end -= 1
    return lines[start:end]


def classify_internal_silence(
    response: Any, short_note_words: Optional[int] = None,
) -> tuple[bool, Optional[int]]:
    """``(silent, note_words)`` for an internal-turn reply.

    ``note_words`` is the word count of the prose beside an own-line marker, ``None`` when the
    reply is not that case (no marker, a bare marker, or the ``[SILENT] ...`` prefix form, which
    all keep the autonomous rule).  ``short_note_words`` ``None`` reads the gateway config.
    """
    if not is_autonomous_silence_response(response):
        return False, None
    stripped = response.strip()
    if _is_marker_line(stripped) or _is_damaged_silent_marker(stripped):
        return True, None
    lines = stripped.splitlines()
    nonblank = [ln for ln in lines if ln.strip()]
    if _opens_with_bracketed_marker(stripped) and not _is_marker_line(nonblank[0]):
        return True, None
    if short_note_words is None:
        short_note_words = _configured_short_note_words()
    if short_note_words <= 0:
        return True, None
    rest = [ln for ln in _drop_edge_marker_lines(lines) if ln.strip()]
    words = sum(_note_word_count(w) for ln in rest for w in ln.split())
    return words <= short_note_words and len(rest) <= 1, words


def _is_wide_letter(ch: str) -> bool:
    # CJK ideographs / kana / hangul: written without spaces, so each counts as a word.
    return ch.isalnum() and unicodedata.east_asian_width(ch) in ("W", "F")


def _note_word_count(token: str) -> int:
    """Words in one whitespace-split token.  A word carries a letter or digit (a bare "—" or "-"
    bullet is not one); each wide CJK letter is its own word, the rest of the token counts once."""
    wide = sum(1 for ch in token if _is_wide_letter(ch))
    narrow = any(ch.isalnum() and not _is_wide_letter(ch) for ch in token)
    return wide + (1 if narrow else 0)


def is_internal_silence_response(response: Any, short_note_words: Optional[int] = None) -> bool:
    """Silence rule for internal-event turns: :func:`is_autonomous_silence_response`, except that
    an own-line marker beside more than a short one-line note is delivered (marker stripped)."""
    return classify_internal_silence(response, short_note_words)[0]


def strip_internal_silence_marker_lines(response: Any) -> Any:
    """Drop the marker lines at either end of an internal reply that is being DELIVERED.

    On an internal turn those lines were control tokens for the gateway (any form the loose rule
    reads: ``NO_REPLY``, ``no reply``, `` `[SILENT]` ``), never content.  A reply that would be
    empty without them is returned unchanged for the silence rules to judge.
    """
    if not isinstance(response, str):
        return response
    lines = response.strip().split("\n")
    kept = _drop_edge_marker_lines(lines)
    if len(kept) == len(lines) or not kept:
        return response
    return "\n".join(kept).strip()


def is_intentional_silence_agent_result(
    agent_result: dict | None, response: Any, *, internal: bool = False,
    short_note_words: Optional[int] = None,
) -> bool:
    """Silence markers suppress delivery only for successful agent turns.

    ``internal`` marks a turn triggered by a system-generated gateway event
    (background-process completion, delegation batch, restore replay).  No
    human is waiting on those, so they get the autonomous-lane rule
    (:func:`is_autonomous_silence_response`: marker on its own first/last
    line); human turns keep the exact-marker rule.

    The loop's quiet exit on a runtime-notification turn (``notification_no_reply``:
    the model was handed a completion/delegation notice and added nothing) counts as
    intentional silence too, and only ever with no text to deliver;
    ``silence_allowed`` still gates it by turn kind at the delivery seam, so a human
    turn that somehow carried the reason gets a visible fallback instead of a drop.
    """
    if not isinstance(agent_result, dict) or agent_result.get("failed"):
        return False
    if agent_result.get("turn_exit_reason") == NOTIFICATION_NO_REPLY_EXIT and not (
        isinstance(response, str) and response.strip()
    ):
        return True
    if internal:
        return is_internal_silence_response(response, short_note_words)
    return is_intentional_silence_response(response)


def display_kind_for_event(event: Any) -> str | None:
    """The persisted user-row kind for a gateway turn: only self-injected events are machinery.

    A scheduled heartbeat prompt is self-injected too (``_heartbeat_session_id`` is stamped only
    by the gateway poller, never inferred from inbound text), but it deliberately stays
    non-internal so authorization and the emergency stop still apply to it.
    """
    from gateway.session_display import admission_display
    if kind := admission_display(event).get("kind"):
        # A canonical admission committed hidden (Desktop widget intent): never a user bubble.
        return kind
    if getattr(event, "internal", False) and _producer_card(event):
        return event.metadata["display_kind"]
    if getattr(event, "internal", False) or getattr(event, "_heartbeat_session_id", None):
        return INTERNAL_NOTIFICATION_DISPLAY_KIND
    return None


def _producer_card(event: Any) -> dict:
    metadata = getattr(event, "metadata", None) or {}
    text = metadata.get("display_text")
    if (getattr(event, "internal", False) and metadata.get("display_kind") in PRODUCER_NOTICE_DISPLAY_KINDS
            and isinstance(text, str) and text.strip()):
        return {"display_text": text}
    return {}


def display_metadata_for_event(event: Any) -> dict:
    """``{"display_text": ...}`` for an internal event whose producer named an async-result card, plus the
    ``title_preview`` (titler-only) a canonical admission committed for this exact event."""
    from gateway.session_display import admission_display
    display = admission_display(event)
    preview = display.get("title_preview")
    return {**_producer_card(event), **({"title_preview": preview} if preview else {}),
            **({"reply_to": display["reply_to"]} if display.get("reply_to") else {})}


def persisted_user_metadata_for_event(event: Any) -> dict:
    """The user row's display metadata: ``display_metadata_for_event`` plus the canonical admission's
    ``submission_id``, which lets a client match a send whose ack it never received to its stored row."""
    from gateway.session_display import admission_submission
    return {**display_metadata_for_event(event), **admission_submission(event)}


def is_machinery_display_kind(display_kind: Any) -> bool:
    """Only a machinery turn may vanish on a bare silence marker; a human turn gets a visible fallback.

    The caller passes the current turn's persisted display kind instead of inferring it from the
    transcript: the inbound user row is not persisted yet, and a previous internal row must never
    authorize silence on a human turn.
    """
    return display_kind in MACHINERY_DISPLAY_KINDS


# LEGACY fallback only (a wake whose producer stamped no ``wake_kind``, e.g. an external caller):
# its own bracket tag (``[kanban review deadman] ...``), a short word label, never a
# ``[IMPORTANT: ...]`` / ``[ASYNC DELEGATION COMPLETE — id]`` sentence. The card id is never read
# from the body any more (t_17ba87a6: a goal text naming a card read as a kanban wake).
_WAKE_TAG_RE = re.compile(r"\A\s*\[([A-Za-z][A-Za-z0-9 _-]{0,39})\]")


def _wake_fallback_label(text: str, metadata: dict) -> str:
    head = text.lstrip()[:64].upper()
    if metadata.get("delegation_id") or head.startswith("[ASYNC DELEGATION"):
        return "delegation"
    if (metadata.get("notification_origin") == "process_registry_synthetic"
            or head.startswith(("[IMPORTANT: BACKGROUND PROCESS", "[BACKGROUND PROCESS"))):
        return "background process"
    return "internal"


def wake_progress_header(message: Any, display_kind: Any, metadata: Optional[dict] = None) -> Optional[str]:
    """The one header line opening an internal wake's progress bubbles, else ``None``.

    Internal wakes share the human's chat; an unattributed tool bubble from a silent wake reads
    as the agent dying mid-turn. Human turns get ``None`` so their bubbles stay unchanged.
    """
    if not is_machinery_display_kind(display_kind) or not isinstance(message, str) or not message.strip():
        return None
    # The producer names the wake (``wake_kind`` + ``wake_sub`` / ``wake_name`` / ``card_id``);
    # the prose is never parsed for it (t_17ba87a6).
    from gateway.wake_kind import wake_label
    label = wake_label(metadata)
    if label is None:
        tag = _WAKE_TAG_RE.match(message)
        legacy = " ".join(tag.group(1).split()) if tag else _wake_fallback_label(message, metadata or {})
        label = f"wake · {legacy}"
        logger.warning(
            "wake header: unlabeled wake (producer stamped no wake_kind; got %r), legacy label %r; "
            "wake opens %r", (metadata or {}).get("wake_kind"), legacy, message.lstrip()[:60])
    from agent.i18n import t
    return t("gateway.progress.wake_head", label=label)


def wake_chrome_muted(display_kind: Any, source: Any, user_config: Optional[dict]) -> bool:
    """True when an internal wake runs in an act-now page channel: its chrome (tool-progress
    bubbles, interim messages, the "still working" heartbeat) is not a page, so it stays out
    (t_c40d3277: ~105 lines/day of "🔔 wake · internal" in fleet #alerts from a /loop watch
    homed there). The final reply is unchanged. ``display.wake_chrome_muted_chats`` lists chat
    ids; unset means the fleet #alerts channel on Discord; ``[]`` disables. Human turns never.
    """
    if not is_machinery_display_kind(display_kind):
        return False
    chat_id = str(getattr(source, "chat_id", "") or "")
    if not chat_id:
        return False
    configured = ((user_config or {}).get("display") or {}).get("wake_chrome_muted_chats")
    if configured is None:
        from gateway.config import Platform
        if getattr(source, "platform", None) != Platform.DISCORD:
            return False
        from gateway.kanban_watchers import _needs_input_channels
        configured = [_needs_input_channels()[0]]
    if not isinstance(configured, (list, tuple, set)):
        configured = [configured]
    return chat_id in {str(c) for c in configured if c}


def route_notice_muted(source: Any, user_config: Optional[dict]) -> bool:
    """True when a route-change notice ("🔄 Model fallback (relay busy): A → B") would post into an
    act-now page channel. A fallback the agent already rode out is telemetry, not a page
    (t_733b4104: 30 lines/day in fleet #alerts from the alerts-handling session). The fleet #logs
    channel is muted too: the banner is agent-only by the #logs rule (Discord 1571854816139944097,
    t_79c10430). The hop is still in the fallback_events ledger, the gateway log and one fleet
    agent-log row (``write_route_notice_agent_log``). ``display.route_notice_muted_chats`` lists
    chat ids; unset means the fleet #alerts and #logs channels on Discord; ``[]`` disables.
    """
    chat_id = str(getattr(source, "chat_id", "") or "")
    if not chat_id:
        return False
    configured = ((user_config or {}).get("display") or {}).get("route_notice_muted_chats")
    if configured is None:
        from gateway.config import Platform
        if getattr(source, "platform", None) != Platform.DISCORD:
            return False
        from gateway.kanban_watchers import _needs_input_channels
        configured = list(_needs_input_channels())
    if not isinstance(configured, (list, tuple, set)):
        configured = [configured]
    return chat_id in {str(c) for c in configured if c}


ROUTE_NOTICE_AGENT_LOG_PRODUCER = "gateway-route-notice"


def write_route_notice_agent_log(source: Any, text: str) -> bool:
    """One fleet agent-log row for a muted route notice (``<fleet root>/scripts/lib/agent_inbox.py``
    write_agent_log, the library the cron #alerts/#logs gates load). False when there is no library
    or the write fails; the caller has already logged the line to the gateway log (t_79c10430)."""
    try:
        from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib
        from hermes_constants import get_hermes_home

        root = _fleet_root(Path(get_hermes_home()))
        lib = _load_lib(root) if root is not None else None
        if lib is None or not hasattr(lib, "write_agent_log"):
            return False
        platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", None))
        lib.write_agent_log(root, ROUTE_NOTICE_AGENT_LOG_PRODUCER, "info", text,
                            platform=str(platform or ""), chat_id=str(getattr(source, "chat_id", "") or ""))
        return True
    except Exception as exc:
        logger.warning("route-change notice: agent-log row not written: %s", exc)
        return False


def lifecycle_notice_muted(platform: Any, chat_id: Any, user_config: Optional[dict]) -> bool:
    """True when a gateway LIFECYCLE notice would post into an act-now page channel: the shutdown
    notice ("⚠️ Hermes is shutting down"), the PLANNED-restart notice ("🔄 Restarted at ... —
    planned") and the automatic compaction announce ("🗜️ Context compacted"). They describe the
    session's own machinery, not something to act on (t_75a91ccc: 11 of 15 lines/day of
    legacy:gateway-progress in fleet #alerts from the alerts-handling session). Each stays in the
    gateway log. ``display.lifecycle_notice_muted_chats`` lists chat ids; unset means the fleet
    #alerts channel on Discord; ``[]`` disables. Takes platform + chat id, not a source: the
    shutdown fan-out may only have a parsed session key.
    """
    chat_id = str(chat_id or "")
    if not chat_id:
        return False
    configured = ((user_config or {}).get("display") or {}).get("lifecycle_notice_muted_chats")
    if configured is None:
        from gateway.config import Platform
        if platform not in (Platform.DISCORD, Platform.DISCORD.value):
            return False
        from gateway.kanban_watchers import _needs_input_channels
        configured = [_needs_input_channels()[0]]
    if not isinstance(configured, (list, tuple, set)):
        configured = [configured]
    return chat_id in {str(c) for c in configured if c}


_COMPACTION_NO_CHANGE_RE = re.compile(r"^🗜️ [^\n:]+: nothing to compact this pass")


def is_compaction_announce(message: Any) -> bool:
    """True for a line from ``_format_compaction_announce`` (agent/fork_ext/compaction_ext.py): the
    "🗜️ Context compacted" head or its no-change close. Not the in-progress "Compacting" status."""
    if not isinstance(message, str):
        return False
    return message.startswith("🗜️ Context compacted") or bool(_COMPACTION_NO_CHANGE_RE.match(message))


def silence_allowed(
    display_kind: Any, reply_expected: Optional[bool] = None, *,
    allow_silence: Optional[bool] = None, agent_result: Optional[dict] = None,
) -> bool:
    """Keep existing exemptions; room opt-in additionally requires a healthy completed result.

    Marker recognition stays with the caller. Extra health restrictions apply only to the new
    room permission, preserving the established internal/unaddressed semantics.
    """
    if is_machinery_display_kind(display_kind) or reply_expected is False:
        return True
    return (allow_silence is True and isinstance(agent_result, dict)
            and not any(agent_result.get(k) for k in ("failed", "partial", "interrupted", "error"))
            and agent_result.get("completed") is not False)


def reply_expected_metadata(reply_expected: Optional[bool]) -> dict:
    """The persisted user row's ``reply_expected`` key, only when the adapter knew; crash recovery
    reads it back to judge a silence marker as the live turn did."""
    return {} if reply_expected is None else {"reply_expected": reply_expected}


# Literal model-emitted control tokens the trailing-line strip removes.  A
# subset of LIVE_GATEWAY_SILENT_MARKERS: the English-word forms ("SILENT",
# "NO REPLY") are excluded because a last line can legitimately say them.
TRAILING_STRIP_TOKENS = frozenset({SILENT_REPLY_TOKEN, "[SILENT]"})


def strip_trailing_silence_marker(response: Any) -> Any:
    """Drop a silence marker sitting alone on the LAST line of a delivered reply.

    Defensive counterpart to the silence rules above.  When a reply is going
    to be delivered anyway (a human turn under the exact-marker rule, where
    ``"short note\\nNO_REPLY"`` is prose, not silence), the trailing control
    token must not reach the chat as literal text (2026-10-03: a kanban
    lifecycle line pasted into a Telegram DM drew a "note + NO_REPLY" reply
    that was delivered verbatim, token included).

    Only a marker on its own final line is removed, and only when other
    content precedes it — a reply that IS the marker is left for the silence
    rules to suppress, and a token buried mid-sentence is untouched.

    Matching is STRICT, unlike the whole-response predicates: the last line
    must be a literal control token (:data:`TRAILING_STRIP_TOKENS`, exact
    case), optionally wrapped in symmetric markdown emphasis or backticks.
    The loose canonicalization (case-folding, ``NO REPLY`` / ``SILENT``,
    edge punctuation) is safe only when the WHOLE reply must be the marker;
    on the last line of a longer human reply it would delete real prose such
    as ``"No reply."`` or ``"Silent."`` (Prism #1668 c7fca8d2bc4c).

    Every consecutive trailing token line goes (``"note\\nNO_REPLY\\nNO_REPLY"``
    loses both), so the strip is idempotent: a path that cleans a reply twice
    delivers what a path that cleans it once does (Prism #1668 c7fca8d2bc4c).
    """
    if not isinstance(response, str):
        return response

    def _is_strip_token(line: str) -> bool:
        t = line.strip()
        while len(t) >= 2 and t[0] == t[-1] and t[0] in "*_`":
            t = t[1:-1].strip()
        return t in TRAILING_STRIP_TOKENS

    lines = response.rstrip().split("\n")
    end = len(lines)
    while end > 0 and (not lines[end - 1].strip() or _is_strip_token(lines[end - 1])):
        end -= 1
    if end == len(lines):
        return response
    head = "\n".join(lines[:end]).rstrip()
    if not head.strip():
        return response
    return head


def is_partial_silence_marker(text: Any) -> bool:
    """True while streamed ``text`` could still resolve to a silence marker.

    A buffer whose canonical form is a non-empty *prefix* of a marker (``"NO"`` on
    the way to ``"NO_REPLY"``, or an exact marker not yet terminated by stream-end)
    is held back so a raw marker is never shown and then retracted.  Divergence
    from every marker, or exceeding the cap, resumes normal streaming.
    """
    return any(
        c and any(marker.startswith(c) for marker in LIVE_GATEWAY_SILENT_MARKERS)
        for c in _canonical_silence_candidates(text)
    )
