"""Durable transcript persistence for ``AIAgent`` (mixin; MRO-resolved from ``run_agent``): SQLite flush
with intrinsic ``_DB_PERSISTED_MARKER`` dedup, ephemeral-scaffolding filtering, explicit
trajectory export."""
import hashlib

import logging
import re
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from agent.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY, _DB_PERSISTED_MARKER, ContextCompressor,
    _strip_persistence_markers, drop_shadowed_checkpoints,
)
from session_rules.checkpoints import newest_checkpoint_carrier
from session_rules.turns import user_originated_turn_view, sanitize_context
from agent.lazy_forward import forward as _forward, forward_static as _forward_static
from agent.message_sanitization import _INTERRUPT_CLOSE_FINISH_REASON

from agent.trajectory import save_trajectory as _save_trajectory_to_file
from agent.turn_step_timing import timed
from agent.message_metadata import (
    ABSORBED_MESSAGE_UIDS, DB_ROW_SNAPSHOT, MERGED_TURN_PREFIX, MESSAGE_UID, ORIGIN, PENDING_USER_CONTENT_REWRITE,
    REPAIR_BOOKKEEPING_FIELDS,
    RESTORED_FROM_STORE, TOOL_CALL_UID, TOOL_CALL_UIDS, TOOL_WRITE_RETRY, TURN_TOKEN, copy_identity_fields, message_identity, tool_call_uid_from_history,
)
from session_rules.origin import (
    JOIN, ORIGIN_SPANS, Part, fit_parts, join_parts, known_origin, parts_of, span_list, spans_of, stamp as stamp_origin,
)
from session_rules.shared_turns import SHARED_TURN, mark_shared, shared_mark
from session_rules.tool_call_uids import tool_call_uid_map
from session_rules.turn_spans import rewrite_user_content, splice_turn_constituent
from session_rules.turns import (
    INFLIGHT_TASK_RESTATEMENT, MERGED_TURN_SPANS, message_uid_or_none, repair_message_sequence, turn_row_index, uid_list, _durable_content,
    _is_ephemeral_scaffolding,
)
from agent.transcript_repair import sync_flushed_message_markers
from persistence.conversation.messages import NewMessage, RowDisposition
from session_rules.turns import _EPHEMERAL_SCAFFOLDING_FLAGS, _IMAGE_PART_TYPES


logger = logging.getLogger("run_agent")  # origin module's name: log records / caplog filters unchanged

# Reasoning/codex fields are role-gated (assistant-only) inside _insert_message_rows.
_ROW_REASONING_KEYS = ("reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items")
_PERSIST_AFTER_ADMISSION_INTERRUPT = "_persist_after_admission_interrupt"


# `_DB_PERSISTED_MARKER` (agent.context_compressor) is the intrinsic "already written to SQLite" marker: an
# id(msg) set can alias a freed dict's address onto a new message, a key on the dict cannot. The `_` prefix is
# mandatory (wire sanitizers strip `_` keys). CONTRACT: the marker asserts the dict's CONTENT is durable as
# written — any in-place mutation that must persist MUST pop it (turn_finalizer, context_compressor).


def _safe_session_filename_component(session_id: str) -> str:
    """Path-safe component for a (possibly untrusted ``X-Hermes-Session-Id``) ID: non ``[A-Za-z0-9_-]`` → ``_``,
    capped, plus a content hash when changed so distinct IDs cannot collide."""
    raw = str(session_id or "").strip()
    sanitized = re.sub(r"[^\w-]", "_", raw).strip("._")[:96] or "session"
    if raw and sanitized == raw:
        return sanitized
    return f"{sanitized}_{hashlib.sha256(raw.encode('utf-8', errors='surrogatepass')).hexdigest()[:12]}"


def _override_replaces_content(msg: dict, content: Any, override: Any) -> bool:
    """May the persist override replace ``content``? A plain-text override must not replace native image/audio
    blocks (a list override is the clean multimodal payload and does), nor a message MERGED with a compaction
    summary (overwriting would drop the summary)."""
    return (
        override is not None
        and not msg.get(COMPRESSED_SUMMARY_METADATA_KEY)
        and (not isinstance(content, list) or isinstance(override, list))
    )


def _turn_override(msg: dict, content: Any, override: Any, turn_uid: Any = None) -> tuple[Any, Any]:
    """``(content, constituent layout or None)`` with only this turn's text replaced. A merged row whose layout
    names the turn (``turn_uid``) is spliced by identity, so the unanswered rows before it and a snapshot or note
    merged after it keep their text; an unknown layout keeps the recorded-prefix rule."""
    spliced = splice_turn_constituent(msg, content, override, turn_uid)
    return spliced if spliced is not None else (_content_with_turn_override(msg, content, override), None)


def _content_with_turn_override(msg: dict, content: Any, override: Any, turn_uid: Any = None) -> Any:
    """Replace only the absorbed current turn, leaving unanswered history intact. The join matches
    ``_merge_consecutive_users``; a row that no longer holds the prefix takes the plain override."""
    if (spliced := splice_turn_constituent(msg, content, override, turn_uid)) is not None:
        return spliced[0]
    prefix = msg.get(MERGED_TURN_PREFIX)
    if isinstance(content, str) and isinstance(override, str) and isinstance(prefix, str) and prefix:
        if content == prefix or content.startswith(prefix + "\n\n"):
            return prefix + "\n\n" + override if override else prefix
    return override


def durable_user_row_content(agent, msg: dict, content: Any, api_content: Any) -> tuple[Any, Any]:
    """``(content, api_content)`` as the current turn's user row is written: the persist override is the
    clean transcript, the live content is what the wire sent — so when they differ and nothing else was
    injected, the live bytes ARE the sidecar. Shared by the flush and the turn-start stamp so the stamp
    matches the row the flush wrote."""
    override = getattr(agent, "_persist_user_message_override", None)
    if _override_replaces_content(msg, content, override):
        if api_content is None and isinstance(content, str) and content != override:
            api_content = content
        content = _content_with_turn_override(msg, content, override, getattr(agent, "_current_turn_message_uid", None))
    return content, api_content


# --- who wrote which part of a joined user row (``display_metadata.origin_spans``, ``session_rules.origin``) ---
# ``(origin, message uid, text[, gap])`` of one part. ``MERGED_TURN_SPANS`` holds the same layout without the origins, in
# memory.
OriginPart = Part


def origin_parts(row: dict) -> Optional[List[OriginPart]]:
    """The parts of a user row in text order: its recorded spans, else the whole row as one part. ``None`` when the
    content is not text. A joined row without a usable layout is one part no uid names."""
    content = row.get("content")
    if not isinstance(content, str):
        return None
    if (parts := parts_of(row)) is not None:
        return parts
    opaque = uid_list(row.get(ABSORBED_MESSAGE_UIDS)) or MERGED_TURN_PREFIX in row
    return [Part(known_origin(row.get(ORIGIN)), None if opaque else message_uid_or_none(row), content)]


def origin_parts_without(row: dict, content: Any, origin: str) -> Optional[List[OriginPart]]:
    """``row``'s parts once a rewrite to ``content`` took out what ``origin`` wrote; ``None`` when that is not what
    is left. Read before the rewrite."""
    parts = origin_parts(row)
    if parts is None or not isinstance(content, str):
        return None
    if len(parts) == 1:
        return [parts[0]._replace(text=content)]
    return [part for part in parts if part.origin != origin]  # ``record_origin_parts`` checks them against the text


def common_origin(parts: Optional[List[OriginPart]]) -> Optional[str]:
    """The one origin every part has, else ``None``."""
    origins = {part[0] for part in parts or ()}
    return origins.pop() if len(origins) == 1 else None


def record_origin_parts(row: dict, parts: Optional[List[OriginPart]]) -> None:
    """Record who wrote ``row``, whose content was just built from ``parts``, joined by a blank line or their own gap.

    One part: the row has that part's origin. Several: ``origin_spans`` names each, and the row keeps an origin only
    when all share it. Parts that do not add up to the content leave neither, so a reader falls back to the wording
    check and never loses a person's words. A layout of only unknown parts says nothing and is not recorded."""
    kept = [Part(*part) for part in parts or () if part[2]]
    if not kept or join_parts(kept) != row.get("content"):
        kept = []
    if (origin := common_origin(kept)) is not None:
        row[ORIGIN] = origin
    else:
        row.pop(ORIGIN, None)
    spans = span_list(kept)
    metadata = row.get("display_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    if len(spans) > 1 and any(span[0] for span in spans):
        row["display_metadata"] = {**metadata, ORIGIN_SPANS: spans}
    elif ORIGIN_SPANS in metadata:
        row["display_metadata"] = {**metadata, ORIGIN_SPANS: None}  # the flush removes the stored layout too


def settle_origin_spans(rows: List[Any]) -> None:
    """Before compacted rows are written as new rows: a layout that does not tile its row's text goes, and the row's
    origin with it."""
    for row in rows:
        metadata = row.get("display_metadata") if isinstance(row, dict) else None
        if not isinstance(metadata, dict) or ORIGIN_SPANS not in metadata or spans_of(row) is not None:
            continue
        if metadata[ORIGIN_SPANS] is not None:
            row.pop(ORIGIN, None)
        _set_origin_spans(row, None)


def record_merged_summary(row: dict, before: Optional[List[OriginPart]], leading: str) -> None:
    """``row`` had a compaction summary merged into it: *leading* is the text now ahead of its old parts. ``""`` is the
    layout that wraps the old text in a header instead: no parts, so no origin either."""
    if row.get("role") == "user":
        record_origin_parts(row, [Part("summary", None, leading.removesuffix("\n\n")), *before] if leading and before else None)


def without_summary_part(row: dict, strip: Callable[[dict], Optional[dict]]) -> Optional[dict]:
    """``strip(row)``, the row without its compaction summary; a joined row keeps who wrote the rest."""
    stripped = strip(row)
    if stripped is not None and ORIGIN_SPANS in (row.get("display_metadata") or {}) and stripped["content"] != row["content"]:
        record_origin_parts(stripped, origin_parts_without(row, stripped["content"], "summary"))
    return stripped


def record_restatement(row: dict, request: dict, frame: str, asked: str, before: Optional[List[OriginPart]]) -> None:
    """``row`` now ends in *frame* and *asked*, the restatement of *request* after the parts *before*. *asked* is the end
    of the request's text, so each part of the request that reaches into it keeps its author and uid; the frame belongs
    to the first of them. A request whose content is not text is one part of unknown origin."""
    if row.get("role") != "user":
        return
    kept: List[OriginPart] = []
    left = len(asked)
    for part in reversed(origin_parts(request) or [Part(None, message_uid_or_none(request), asked)]):
        if left <= 0:
            break
        kept.insert(0, part._replace(text=part.text[-left:]))
        left -= len(part.text) + part.gap
    if before is not None and kept:
        record_origin_parts(row, [*before, kept[0]._replace(text=frame + kept[0].text, gap=JOIN), *kept[1:]])
    else:
        record_origin_parts(row, None)


def replace_context_note(row: dict, kept: Any, content: Any, note: Optional[str] = None) -> None:
    """Rewrite ``row`` to *content*: *kept*, which is the row without its old task list, and then the new *note*."""
    parts = origin_parts_without(row, kept, "context_note")
    rewrite_user_content(row, content)
    if note:
        parts = parts and [*parts, Part("context_note", None, note)]
    if note or parts is not None:
        record_origin_parts(row, parts)
        settle_origin_spans([row])


# The agent whose turn runs in this context.
_TURN_AGENT: ContextVar[Any] = ContextVar("hermes_origin_turn_agent", default=None)


@contextmanager
def turn_row_scope(agent) -> Iterator[None]:
    """For one turn, ``turn_row_origin`` reads the turn's own row off *agent*."""
    token = _TURN_AGENT.set(agent)
    try:
        yield
    finally:
        _TURN_AGENT.reset(token)


def turn_row_origin(user_message: Any) -> Dict[str, str]:
    """``{"origin": ...}`` of the running turn's own user row when it holds exactly *user_message*, else ``{}``: a row
    of unknown origin is restored as unknown, which counts as a person's."""
    row = getattr(_TURN_AGENT.get(), "_current_turn_staged", None)
    origin = known_origin(row.get(ORIGIN)) if isinstance(row, dict) and row.get("content") == user_message else None
    return {ORIGIN: origin} if origin else {}


def stamp_review_prompt(agent, row: dict) -> None:
    """*row* opens a turn: in a background review that is the review prompt, whoever started the review."""
    if getattr(agent, "_memory_write_origin", None) == "background_review":
        stamp_origin(row, "review")


def _set_origin_spans(row: dict, spans: Optional[list]) -> None:
    """Set or remove the layout; metadata left empty goes, as if it had never been there."""
    metadata = {k: v for k, v in (row.get("display_metadata") or {}).items() if k != ORIGIN_SPANS}
    if spans:
        metadata[ORIGIN_SPANS] = spans
    if metadata:
        row["display_metadata"] = metadata
    else:
        row.pop("display_metadata", None)


def repair_message_sequence_with_origins(agent, messages: list[dict]) -> int:
    """``repair_message_sequence``, recording on each user row it folded others into who wrote which part. The repair
    keeps order, so a survivor holds its own text and that of every user row up to the next survivor."""
    before = [(msg, origin_parts(msg)) for msg in messages if isinstance(msg, dict) and msg.get("role") == "user"]
    repairs = repair_message_sequence(agent, messages)
    if repairs <= 0:
        return repairs
    kept = {id(msg) for msg in messages}
    joined: list[tuple[dict, list]] = []
    for msg, parts in before:
        if id(msg) in kept:
            joined.append((msg, [parts]))
        elif joined:
            joined[-1][1].append(parts)
    for msg, groups in joined:
        if len(groups) > 1:
            record_origin_parts(msg, None if None in groups else [part for parts in groups for part in parts])
    return repairs


def _origin_parts_with_override(agent, msg: dict) -> Optional[List[OriginPart]]:
    """``msg``'s parts with the persist override in place of the current turn's own; ``None`` when no one part is it."""
    turn_uid, override = getattr(agent, "_current_turn_message_uid", None), getattr(agent, "_persist_user_message_override", None)
    parts = origin_parts(msg) or []
    if not isinstance(override, str):
        return None
    if (sent := _input_parts(agent, msg)) is not None:
        return fit_parts(override, sent)
    if [part.uid for part in parts].count(turn_uid) != 1:
        return None
    return [part._replace(text=override) if part.uid == turn_uid else part for part in parts]


def _input_parts(agent, msg: dict) -> Optional[List[OriginPart]]:
    """The parts of the current turn's own input when it was joined from several messages and *msg* holds it alone."""
    uid = message_uid_or_none(msg)
    if not uid or uid != getattr(agent, "_current_turn_message_uid", None) or (
            MERGED_TURN_PREFIX in msg or uid_list(msg.get(ABSORBED_MESSAGE_UIDS))):
        return None
    return vars(agent).get("_current_turn_input_parts")


# A cached agent can serve unrelated turns. Bind the producer only around its call,
# and only for that agent (a nested child has its own producer).
_input_origin: ContextVar = ContextVar("input_origin", default=None)


@contextmanager
def input_origin(agent, origin, parts=None):
    """*parts*: who wrote which part of an input joined from several messages, which then has no one *origin*."""
    token = _input_origin.set((agent, origin, parts))
    try:
        yield
    finally:
        _input_origin.reset(token)


def stage_input_origin(agent, msg: dict, *, adopted: bool) -> None:
    """Record who wrote the turn's new row *msg*: ``input_origin``'s answer, else what the agent's platform says. The
    text the host put around joined messages (a sender's name, a note) is a part of unknown origin. *adopted*: the row
    was stored, with its origin, before the turn."""
    bound = _input_origin.get()
    if bound and bound[0] is agent:
        origin, parts = bound[1:]
    else:
        origin, parts = {"subagent": "branch_task", "cron": "cron", "api_server": "client"}.get(getattr(agent, "platform", None) or ""), None
    if adopted:
        origin = parts = None
    if origin:
        stamp_origin(msg, origin)
    agent._current_turn_input_parts = parts
    if parts and (fitted := fit_parts(msg.get("content"), parts)):
        record_origin_parts(msg, fitted)


def _fit_origin_spans(agent, msg: dict, row: dict) -> None:
    """Make the layout on a row about to be written describe the text it stores: the persist override replaces the
    current turn's own part."""
    metadata = msg.get("display_metadata")
    if row["role"] != "user":
        return
    if not isinstance(metadata, dict) or not metadata.get(ORIGIN_SPANS):
        # The sent text did not hold the turn's parts as they were joined; the stored one may.
        if row["content"] != msg.get("content") and _input_parts(agent, msg) is not None:
            record_origin_parts(row, _origin_parts_with_override(agent, msg))
        return
    if row["content"] == msg.get("content") or not isinstance(row["content"], str):
        if spans_of(row) is None:
            record_origin_parts(row, None)
        return
    record_origin_parts(row, _origin_parts_with_override(agent, msg))


@contextmanager
def _origin_spans_apart(agent, batch_rows: list[dict], batch_msgs: list[dict]) -> Iterator[None]:
    """Write each batch row's layout where the store takes it, and leave the live dict saying what the stored row says.

    A new row carries its layout. A rewrite of a stored row covers only its content columns and hands back metadata
    the live dict lacks, so there the layout is taken off both dicts and merged into the row after the write. A write
    that raises leaves the live dicts as they were."""
    before, rewritten = [], []
    for row, msg in zip(batch_rows, batch_msgs):
        live, metadata = msg.get("display_metadata"), row.get("display_metadata")
        if row["role"] != "user" or not (isinstance(live, dict) and ORIGIN_SPANS in live):
            continue
        before.append((msg, live))
        spans = metadata.get(ORIGIN_SPANS) if isinstance(metadata, dict) else None
        if isinstance(row.get("_row_id"), int) or isinstance(row.get(DB_ROW_SNAPSHOT), str):
            rewritten.append((msg, spans))
            spans = None
        _set_origin_spans(row, spans)
        row.setdefault("display_metadata", None)
        _set_origin_spans(msg, spans)
    try:
        yield
    except BaseException:
        for msg, live in before:
            msg["display_metadata"] = live
        raise
    for msg, spans in rewritten:
        if _merge_origin_spans(agent, msg.get("_row_id") or msg.get("_db_persisted_row_id"), spans) and spans:
            _set_origin_spans(msg, spans)


def _store_opener_mark(agent, messages: list[dict]) -> None:
    """Store whether the running turn is a shared one (session_rules/shared_turns.py) on the row that opened it. The write
    of new rows is not enough: the row may be stored before (a surface wrote it at submit, or words of a shared chat
    joined the turn later), and a compaction puts a copy in its place. So it is found by the turn's uid."""
    mark = vars(agent).get("_opener_mark")
    if mark is None:
        return
    rows = _opener_rows(messages, vars(agent).get("_current_turn_message_uid"), mark)
    landed, first = bool(rows), None
    for row in rows:
        if mark or shared_mark(row) is None:   # a merge may have made a private opener shared
            mark_shared(row, mark)
        try:
            stored = _stored_row_id(agent, row)
        except Exception:
            logger.warning("the row that opened the turn was not looked up", exc_info=True)
            return
        landed = stored is not None and _merge_row_metadata(agent, stored, {SHARED_TURN: shared_mark(row)}) and landed
        first = stored if row is rows[0] else first
    if mark and first is not None:
        landed = _mark_stored_behind(agent, first) and landed
    if landed:
        agent._opener_mark = None


def _mark_stored_behind(agent, first: int) -> bool:
    """A compaction may have written "private" on a stored row of the running turn that no dict stands for any more: the
    repair joins a tool call to the summary before it. So the active rows behind *first* are read too."""
    verbs = _user_row_verbs(agent)
    try:
        behind = [row_id for row_id in verbs.active_message_ids(agent.session_id) if row_id > first]
        private = [row.id for row in verbs.get_messages_by_ids(agent.session_id, behind)
                   if (row.display_metadata or {}).get(SHARED_TURN) is False] if behind else []
    except Exception:
        logger.warning("the stored rows of a shared turn were not read", exc_info=True)
        return False
    return all([_merge_row_metadata(agent, row_id, {SHARED_TURN: True}) for row_id in private])


def _opener_rows(messages: list[dict], turn_uid: Any, mark: bool) -> list[dict]:
    """The rows that hold the words the running turn opened with. A compaction inside the turn puts them in its summary;
    it may also restate the request in a row behind that summary, and a mark there does not reach back. It may have
    written "private" on a row it kept behind them (``mark_rewritten``), where a mark before it ends: the rows with a mark
    are among them, whatever it says now, so that a write that failed is made again."""
    index = turn_row_index(messages, turn_uid)
    if not mark:
        return messages[index:index + 1] if index >= 0 else []
    start = index
    if index < 0 or (messages[index].get("display_metadata") or {}).get(INFLIGHT_TASK_RESTATEMENT):
        start = next((at for at in reversed(range(index if index >= 0 else len(messages)))
                      if isinstance(messages[at], dict) and messages[at].get(COMPRESSED_SUMMARY_METADATA_KEY)), index)
    if start < 0:
        return []
    return [row for at, row in enumerate(messages[start:], start) if at in (start, index) or shared_mark(row) is not None]


def _stored_row_id(agent, row: dict) -> Optional[int]:
    """The active stored row of *row*: a user row by its uid, else (a summary may have none) by its row id."""
    verbs = _user_row_verbs(agent)
    find, uid = getattr(verbs, "active_user_row_by_message_uid", None), message_uid_or_none(row)
    if row.get("role") == "user" and callable(find) and uid and (found := find(agent.session_id, uid)):
        return found[0]
    find, row_id = getattr(verbs, "resolve_active_row_id", None), row.get("_row_id") or row.get("_db_persisted_row_id")
    return find(agent.session_id, row_id) if callable(find) and row_id else None


def _merge_origin_spans(agent, row_id: Any, spans: Optional[list]) -> bool:
    """Merge a layout into its stored row (``None`` removes the stored one); whether it landed."""
    return _merge_row_metadata(agent, row_id, {ORIGIN_SPANS: spans})


def _merge_row_metadata(agent, row_id: Any, patch: dict[str, Any]) -> bool:
    """Merge *patch* into a stored row's ``display_metadata``; whether it landed."""
    merge = getattr(_user_row_verbs(agent), "merge_message_display_metadata", None)
    if not isinstance(row_id, int) or not callable(merge):
        return False
    try:
        return bool(merge(agent.session_id, row_id, display_kind=None, display_metadata=patch))
    except Exception:
        logger.warning("%s of row %s was not stored", "/".join(patch), row_id, exc_info=True)
        return False


def _summary_display_kind(msg: dict) -> Any:
    """Standalone handoffs are hidden so they never occupy the active user slot in retry/undo dispatch;
    merge-into-tail carriers keep their prior visibility."""
    if (
        msg.get(COMPRESSED_SUMMARY_METADATA_KEY)
        and user_originated_turn_view(msg) is None
        and (
            ContextCompressor.classify_summary_content(msg.get("content")) == "standalone"
            or not msg.get("_compressed_summary_has_user_turn")
        )
    ):
        return "hidden"
    return msg.get("display_kind")


def _persist_lock(agent):
    """Close and turn-start persistence can run on separate CLI threads: one critical section.

    ``__init__`` always creates ``_session_persist_lock``; only ``object.__new__``-built test stubs lack it
    (they run unlocked, matching the historical ``if persist_lock is None`` branch).
    """
    lock = getattr(agent, "_session_persist_lock", None)
    return nullcontext() if lock is None else lock


def adopt_unanswered_turn(
    history: list[dict[str, Any]], query: Any, agent: Any, *,
    expected_uids: Optional[tuple[Optional[str], ...]] = None,
) -> bool:
    """Re-stage the transcript's unanswered tail row as THIS turn's user message; True when adopted.

    A dispatcher's re-run of a failed delivery turn resumes the DM its first attempt already persisted
    instead of appending it again. Rows loaded from the store are born durable (``_rows_to_conversation``),
    so handing the tail row back as ``agent._pending_cli_user_message`` makes ``_stage_turn_user_message``
    reuse it as this turn's user dict and the flush writes no second row. The one user is the peer-DM
    lane's re-run (``resume_unanswered_turn`` in ``gateway.platforms.api_server``, #115325): in process it
    calls this on the agent it just built for the re-run; under the session authority the admission
    carries ``resume_unanswered`` and ``gateway.run_turn_runner`` calls it on the admitted history
    when its tail is that bare user row (a tool suffix there keeps the completed work in view).
    The owner-side Bot Chat retry (``gateway.session_bot._maybe_retry``) does not adopt: its failed
    turn is already closed by the durable failed-turn boundary, which this function declines by design.

    The DM is not always the literal tail: a turn that died mid-way persisted its tool scaffolding — assistant
    ``tool_calls`` rows and their ``tool`` results — behind the DM before the failure text was built, and the
    dispatcher retries that too. The DM is still unanswered while nothing after it is a plain assistant reply,
    so it is adopted and the failed attempt's scaffolding leaves the in-memory transcript: the re-run starts
    the turn over from the DM (the rows stay in the DB as the record of the failed attempt; the re-run's
    answer lands after them as a valid continuation). Anything else declines — no user row at the tail, or a
    different text there — so a person's deliberate re-send of the same text is never swallowed.
    """
    from agent.route_note_ingest import relabel_route_note_content
    from agent.turn_context import STAGED_TURN_RAW_KEY

    idx = next((i for i in range(len(history) - 1, -1, -1)
                if isinstance(history[i], dict) and history[i].get("role") == "user"), None)
    # E11: the first attempt stored the DM relabelled; the dispatcher re-sends the raw query. Both
    # sides are the same submission here by construction (the dispatcher vouches for the re-run).
    if idx is None or history[idx].get("content") not in (query, relabel_route_note_content(query)):
        return False
    if not all(isinstance(row, dict) and (row.get("role") == "tool" or (row.get("role") == "assistant" and row.get("tool_calls")))
               for row in history[idx + 1:]):
        return False
    tail = history[idx]
    # The lease may reload the DM and its scaffolding. Never restart newer work,
    # even if a different delivery has exactly the same text.
    if expected_uids is None:
        agent._adopted_turn = history[idx:]
    elif None in expected_uids or tuple(message_uid_or_none(row) for row in history[idx:]) != expected_uids:
        return False
    del history[idx:]
    tail[_DB_PERSISTED_MARKER] = True
    tail[STAGED_TURN_RAW_KEY] = query  # staging matches on the raw turn text
    agent._pending_cli_user_message = tail
    return True


def resume_unanswered_history(history: list[dict], user_message: Any, agent: Any) -> list[dict]:
    """Adopt a bare or prunable-read-only-scaffolding user suffix on retry (#115325), then repair.

    Shared by direct API-server retries and ``TurnRunner``: a surviving tool suffix is completed or
    uncertain work the re-run must keep visible rather than popping, while prunable read-only
    scaffolding behind the DM collapses back to a bare user tail and is adopted from the raw
    history first so lease UID validation matches the stored durable suffix.
    """
    if isinstance(history, list) and history:
        from session_rules.turns import repair_message_sequence
        last_user = next(
            (i for i in range(len(history) - 1, -1, -1)
             if isinstance(history[i], dict) and history[i].get("role") == "user"),
            None,
        )
        if last_user is not None:
            if last_user == len(history) - 1:
                adopt_unanswered_turn(history, user_message, agent)
            else:
                from copy import deepcopy
                suffix = deepcopy(history[last_user:])
                repair_message_sequence(None, suffix, store_read=True)
                if len(suffix) == 1 and isinstance(suffix[0], dict) and suffix[0].get("role") == "user":
                    adopt_unanswered_turn(history, user_message, agent)
        repair_message_sequence(None, history, store_read=True)
    return history


# --- flush phases (module-level so the flush also works bound onto duck-typed agents) ---

def _db_flush_seed_ids(agent) -> set:
    """One-shot ``_flushed_db_message_ids`` seed (same session, after a non-empty flush); the scan translates
    it to markers and the flush clears it."""
    current_session_id = getattr(agent, "session_id", None)
    same_session = getattr(agent, "_flushed_db_message_session_id", None) == current_session_id
    seed_ids = getattr(agent, "_flushed_db_message_ids", None) if same_session and agent._last_flushed_db_idx != 0 else None
    if not same_session or agent._last_flushed_db_idx == 0:
        # Fork row bookkeeping is per session: a new session id must not inherit row ids / content refs.
        agent._flushed_db_row_ids = {}
        agent._flushed_db_content_refs = {}
        agent._interrupt_close_repersisted_ids = set()
    agent._flushed_db_message_session_id = current_session_id
    return seed_ids if isinstance(seed_ids, set) else set()


def _db_flush_fork_state(agent) -> tuple[dict[int, int], dict[int, Any], set]:
    """``(flushed_row_ids, content_refs, repersisted_ids)`` — the fork's in-place re-persist bookkeeping.

    ``flushed_row_ids`` maps ``id(msg)`` → durable row id; ``content_refs`` maps a flushed ``tool`` row id →
    the exact content object written (content is replaced, never edited, so identity detects a
    run-budget append after the per-result flush); ``repersisted_ids`` holds ``id(msg)`` of rows whose
    ``interrupt_close`` flag is already durable. Created lazily: ``object.__new__`` test agents lack them.
    """
    flushed_row_ids = getattr(agent, "_flushed_db_row_ids", None)
    if not isinstance(flushed_row_ids, dict):
        flushed_row_ids = {}
        agent._flushed_db_row_ids = flushed_row_ids
    content_refs = getattr(agent, "_flushed_db_content_refs", None)
    if not isinstance(content_refs, dict):
        content_refs = {}
        agent._flushed_db_content_refs = content_refs
    repersisted_ids = getattr(agent, "_interrupt_close_repersisted_ids", None)
    if not isinstance(repersisted_ids, set):
        repersisted_ids = set()
        agent._interrupt_close_repersisted_ids = repersisted_ids
    return flushed_row_ids, content_refs, repersisted_ids


# Fork flush helpers live beside the flush (upstream moved it here); a lazy `from run_agent import`
# fails closed whenever run_agent is swapped in sys.modules, and the row is silently never written.
# Fields the fork stamps onto an ALREADY-FLUSHED message dict in place. The
# incremental flush's bounded prefix scan matches on object identity, which
# proves "same object" but NOT "same content" — so a message carrying one of
# these must never be skipped as part of the matched prefix, or the in-place
# stamp is silently lost on re-flush (an interrupted turn then reads back as a
# clean one). Keep this list in sync with any new in-place mutation site.
_MUTABLE_FLUSH_STATE_FIELDS = ("finish_reason", PENDING_USER_CONTENT_REWRITE)


def _has_mutable_flush_state(msg: Any) -> bool:
    """True when *msg* carries a field the fork may have stamped in place."""
    return isinstance(msg, dict) and any(
        msg.get(field) is not None for field in _MUTABLE_FLUSH_STATE_FIELDS
    )


def _persisted_content_projection(msg: dict[str, Any], content: Any) -> Any:
    """The ``content`` value the flush writes for *msg* (image-free text).

    Shared by the first write and the in-place content re-persist so both
    store the same projection of a multimodal list.
    """
    from agent.tool_dispatch_helpers import _multimodal_message_text_projection

    _multimodal_projection = _multimodal_message_text_projection(
        {**msg, "content": content}  # sidecar-exempt: input of a text projection, never sent
    )
    if _multimodal_projection is not None:
        return _multimodal_projection
    return _durable_content(content)


def _tool_content_mutated_since_flush(msg: Any, content_refs: dict[int, Any]) -> bool:
    """True when a flushed ``role:"tool"`` row's live content was replaced.

    The flush is append-only, but the run-budget notice appends
    text to the current turn's newest tool result AFTER the sequential
    executor already flushed it. ``content_refs`` maps the row id to the exact
    content object that was written; content is replaced (never edited in
    place), so an identity check is O(1) and catches every such writer.
    """
    if not isinstance(msg, dict) or msg.get("role") != "tool":
        return False
    row_id = msg.get("_db_persisted_row_id")
    if not isinstance(row_id, int) or row_id not in content_refs:
        return False
    return content_refs[row_id] is not msg.get("content")


def _db_flush_uid_sets(agent) -> tuple[set[str], set[str]]:
    """``message_uid``s seen durable in this session or reserved for a batch (a reservation is not proof of
    commit), and the subset awaiting acknowledgement of a tool batch."""
    session_id = getattr(agent, "session_id", None)
    scope = getattr(agent, "_db_store_uid_scope", None)
    if not (isinstance(scope, tuple) and scope[0] == session_id):
        scope = agent._db_store_uid_scope = (session_id, set(), set())
    return scope[1], scope[2]


def _db_flush_scan_start(agent, messages: list[dict]) -> int:
    """Skip the identity-matched, still-marked prefix of the previous flush's snapshot.

    Identity proves the same dict OBJECT, not the same CONTENT: the fork mutates an already-flushed
    tail in place (``close_interrupted_tool_sequence`` stamps ``finish_reason="interrupt_close"``; a
    /steer appends to the newest tool result). Stop the prefix skip at the first message carrying a
    mutation-sensitive field so those rows are always re-examined (parity merge 2026-08-08).
    """
    _, content_refs, _ = _db_flush_fork_state(agent)
    scan_start = 0
    for prev, cur in zip(getattr(agent, "_db_flush_scan_prefix", None) or (), messages):
        if (
            cur is not prev or not cur.get(_DB_PERSISTED_MARKER)
            or _has_mutable_flush_state(cur) or _tool_content_mutated_since_flush(cur, content_refs)
        ):
            break
        scan_start += 1
    return scan_start


def _user_row_verbs(agent) -> Any:
    """Where one stored user row is rewritten: the storage interface, else the session store the agent was given."""
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    return agent._session_db if store is None else store.messages


def _fork_row_verbs(agent) -> Any:
    """Like :func:`_user_row_verbs`, for the fork-only verbs (``store.fork``, persistence/sqlite/fork.py)."""
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    return agent._session_db if store is None else store.fork


def _db_flush_repersist_in_place(agent, msg: dict, flushed_row_ids: dict[int, int], content_refs: dict[int, Any],
                                 repersisted_ids: set) -> Any:
    """Re-persist the two fields the fork stamps onto an ALREADY-FLUSHED dict in place.

    * ``finish_reason="interrupt_close"`` (``close_interrupted_tool_sequence`` on a plain-text assistant
      tail): one targeted ``update_message_finish_reason`` so the resume discriminator survives reload.
    * A flushed ``tool`` row whose content was replaced (the run-budget notice appended after the
      per-result flush): rewrite the row to the sent bytes so replay sends what was sent (t_a17e2305).

    Returns the content to APPEND as a new row when a pending user-row rewrite cannot land on its row
    (row confirmed absent, or still pending after the retry bound), else ``None``.
    """
    msg_id = id(msg)
    append_content = _retry_pending_user_rewrite(agent, msg)
    if _tool_content_mutated_since_flush(msg, content_refs):
        row_id = msg["_db_persisted_row_id"]
        before = content_refs[row_id]
        stored, sent = _persisted_content_projection(msg, before), _persisted_content_projection(msg, msg.get("content"))
        if isinstance(stored, str) and isinstance(sent, str) and sent != stored and sent.startswith(stored):
            sync_rewritten_tool_rows(agent, [msg], [before])
        else:
            content_refs[row_id] = msg.get("content")  # an expired image or a prune: that writer owns the row
    if msg.get("finish_reason") == _INTERRUPT_CLOSE_FINISH_REASON and msg_id not in repersisted_ids:
        row_id = msg.get("_row_id") or msg.get("_db_persisted_row_id") or flushed_row_ids.get(msg_id)
        if isinstance(row_id, int):
            try:
                _fork_row_verbs(agent).update_message_finish_reason(agent.session_id, row_id, _INTERRUPT_CLOSE_FINISH_REASON)
                repersisted_ids.add(msg_id)
            except Exception as e:
                logger.warning("interrupt_close re-persist failed (row=%s): %s", row_id, e)
    return append_content


def write_user_row_content(agent, msg: dict, session_id: str, row_id: int, content: Any, *,
                           api_content: Optional[str] = None,
                           display_metadata_patch: Optional[dict[str, Any]] = None) -> int:
    """THE committer of a live user row's full content (and optional ``api_content`` sidecar) onto its
    durable row. A write that lands RETIRES any pending rewrite addressed to that row: the pending
    bytes are older than what was just committed, and a later flush retrying them would overwrite it.

    While a rewrite is pending the stored ``content`` is still the pre-rewrite bytes, so the sidecar's
    content-guarded update would match nothing: the current content is committed first, in the same
    lock the caller holds. The pending entry is the WHOLE update (content, sidecar, metadata patch), so a
    write that lands only partly is retried in full, and the entry clears only when all of it has landed."""
    db = _user_row_verbs(agent)
    pending = msg.get(PENDING_USER_CONTENT_REWRITE)
    if pending is not None:
        # Never older than the content being committed now: if this write does not land, the flush
        # retries THESE bytes, not the ones staged before them.
        attempts = pending[2] if len(pending) > 2 else 0
        update = {k: v for k, v in (("api_content", api_content),
                                    ("display_metadata_patch", display_metadata_patch)) if v is not None}
        msg[PENDING_USER_CONTENT_REWRITE] = (pending[0], content, attempts, update) if update \
            else (pending[0], content, attempts)
    written = _write_user_row_update(db, session_id, row_id, content, api_content=api_content,
                                     display_metadata_patch=display_metadata_patch, content_pending=pending is not None)
    if written > 0:
        msg.pop(PENDING_USER_CONTENT_REWRITE, None)
    return written


def _landed(written: Any) -> int:
    """Rows written as an int: the interface answers a bool, a worker's session store a row count."""
    return int(written) if isinstance(written, int) and written > 0 else 0


def _write_user_row_update(db, session_id: str, row_id: int, content: Any, *, api_content: Optional[str],
                           display_metadata_patch: Optional[dict[str, Any]], content_pending: bool) -> int:
    """Write one user-row update; the row count when ALL of it landed, else 0. ``content_pending``: the
    stored content may still be older bytes, so it is committed before the content-guarded sidecar."""
    if api_content is None:
        written = db.set_user_message_content(session_id, row_id, content,
                                              display_metadata_patch=display_metadata_patch)
        return _landed(written)
    if content_pending and not _landed(db.set_user_message_content(session_id, row_id, content)):
        return 0
    written = db.set_message_api_content(session_id, row_id, content, api_content,
                                         display_metadata_patch=display_metadata_patch)
    return _landed(written)


# Flushes a pending user-row rewrite may stay unresolved before the flush appends the row instead.
# A duplicate row is recoverable; a submission that is never stored is not.
_PENDING_USER_REWRITE_MAX_FLUSHES = 3


def _retry_pending_user_rewrite(agent, msg: dict) -> Any:
    """Retry a staged user row's deferred rewrite (turn_context E11 relabel) on the row it addresses.

    Terminates: a lookup that SUCCEEDS with no active row (row confirmed absent), or a rewrite still
    pending after ``_PENDING_USER_REWRITE_MAX_FLUSHES`` flushes, drops the row identity and returns the
    content so the caller appends it. Only a raised error keeps the row addressed for the next flush.
    The pending field itself is cleared once the rewrite or the append commits."""
    pending = msg.get(PENDING_USER_CONTENT_REWRITE)
    if pending is None:
        return None
    session_id, content, *rest = pending
    attempts = (rest[0] if rest else 0) + 1
    update = rest[1] if len(rest) > 1 and isinstance(rest[1], dict) else {}
    row_id = msg.get("_row_id")
    if isinstance(row_id, int):
        try:
            db = _user_row_verbs(agent)
            active_id = db.resolve_active_row_id(session_id, row_id)
            # The whole update is replayed (content, then sidecar + metadata); it clears only when all landed.
            if active_id is not None and _write_user_row_update(
                    db, session_id, active_id, content, api_content=update.get("api_content"),
                    display_metadata_patch=update.get("display_metadata_patch"), content_pending=True) > 0:
                msg["_row_id"] = active_id
                msg.pop(PENDING_USER_CONTENT_REWRITE, None)
                return None
            if active_id is None:
                attempts = _PENDING_USER_REWRITE_MAX_FLUSHES  # confirmed absent: append now
        except Exception as e:
            logger.warning("pending user-row rewrite failed (row=%s, flush %d): %s", row_id, attempts, e)
        if attempts < _PENDING_USER_REWRITE_MAX_FLUSHES:
            msg[PENDING_USER_CONTENT_REWRITE] = (session_id, content, attempts, *([update] if update else []))
            return None
        logger.warning("pending user-row rewrite of row=%s did not land after %d flush(es); appending the "
                       "relabelled row (a duplicate is possible, a lost submission is not)", row_id, attempts)
        msg.pop("_row_id", None)
        msg.pop(DB_ROW_SNAPSHOT, None)
    # The appended row carries the whole update too: its sidecar and metadata ride the live dict.
    if update.get("api_content") is not None:
        msg["api_content"] = update["api_content"]
    if update.get("display_metadata_patch"):
        msg["display_metadata"] = {**(msg.get("display_metadata") or {}), **update["display_metadata_patch"]}
    return content


def _db_flush_row(agent, msg: dict, is_current_turn_user: bool) -> dict[str, Any]:
    """Build the session-db row for ``msg``, applying the persist override to THIS row only."""
    role = msg.get("role", "unknown")
    content = msg.get("content")
    # api_content sidecar: exact bytes sent to the API when they differ from clean content (replay parity).
    api_content = msg.get("api_content") if isinstance(msg.get("api_content"), str) else None
    timestamp = msg.get("timestamp")
    # Load-bearing for restart drain-window recovery dedup (has_platform_message_id).
    platform_id = msg.get("platform_message_id") or msg.get("message_id")
    if is_current_turn_user and role == "user":
        content, api_content = durable_user_row_content(agent, msg, content, api_content)
        ov_timestamp = getattr(agent, "_persist_user_message_timestamp", None)
        timestamp = timestamp if ov_timestamp is None else ov_timestamp
        # The interrupted-turn platform id (#48677 backfill dedupe) is stamped on the WRITTEN row so a
        # later backfill-on-reconnect sees the turn is already persisted; the live dict is never mutated
        # (parity with content/timestamp). Drain-window message-loss SPEC D-10.
        ov_platform_id = getattr(agent, "_persist_user_message_platform_id", None)
        if ov_platform_id is not None and not platform_id:
            platform_id = ov_platform_id
    if api_content == content:
        api_content = None
    # get_messages_as_conversation replays rows through sanitize_context().strip(); capture the sent bytes
    # when they would differ (compared in wire form).
    if (
        api_content is None and role in ("user", "assistant") and isinstance(content, str) and content
        and sanitize_context(content).strip() != content.strip()
    ):
        api_content = content
    # Key order is the divert-JSONL wire order (divert_session_transcript_jsonl).
    # Fork: persist the same image-free projection the next turn boundary uses (the exact
    # producer ``text_summary`` sidecar wins over the generic text+[screenshot] projection), so
    # live history and rebuilt requests stay byte-identical (tests/agent/test_tool_name_db_persistence).
    row = {
        "role": role, "content": _persisted_content_projection(msg, content),
        "tool_name": msg.get("tool_name") or (msg.get("name") if role == "tool" else None),
        "tool_calls": msg["tool_calls"] if isinstance(msg.get("tool_calls"), list) else None,
        "tool_call_id": msg.get("tool_call_id"), "effect_disposition": msg.get("effect_disposition"),
        "token_count": msg.get("token_count"), "finish_reason": msg.get("finish_reason"),
        **{k: msg.get(k) for k in _ROW_REASONING_KEYS},
        "_compressed_summary": bool(msg.get(COMPRESSED_SUMMARY_METADATA_KEY)),
        "timestamp": timestamp, "api_content": api_content,
        "display_kind": _summary_display_kind(msg), "display_metadata": msg.get("display_metadata"),
        "platform_message_id": platform_id,
        "observed": bool(msg.get("observed")),
    }
    if isinstance(msg.get("_row_id"), int):
        row["_row_id"] = msg["_row_id"]
    # The merge witness rides on the survivor's row (an owned column: a row-addressed rewrite of the
    # survivor writes it too), so a restart sees which rows the composite folded.
    copy_identity_fields(msg, row)
    _fit_origin_spans(agent, msg, row)
    if isinstance(msg.get(DB_ROW_SNAPSHOT), str):
        row[DB_ROW_SNAPSHOT] = msg[DB_ROW_SNAPSHOT]
        if MERGED_TURN_PREFIX in msg:  # the rewrite then stores the joined row's origin too, "none" included
            row[MERGED_TURN_PREFIX] = ""
    return row


def sync_rewritten_tool_rows(agent, batch: list[dict], contents_before: list[Any]) -> int:
    """Carry a rewrite of already-flushed tool results onto their durable rows; returns the rows
    rewritten. Callers: the turn budget's end-of-batch spill stubs, and the guardrail output a
    concurrent result that finished ahead gets once it joins the transcript mid-batch.

    Each result was flushed as it landed, so its row holds the full body. Replay reads the
    store, so a row left stale reloads the spilled bytes next turn: the request grows by
    everything the budget removed and its cached prefix diverges at the first spilled row.
    The full body survives as the archived twin ``rewrite_pruned_rows`` keeps, beside the
    spill file. A store without the in-place writer, or a row another writer moved, keeps
    today's row.
    """
    from agent.agent_init_session import agent_interface
    session_db, session_id = getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
    store = agent_interface(agent)
    rewrite = getattr(session_db, "rewrite_pruned_rows", None)
    if getattr(agent, "_persist_disabled", False) or not session_id or (store is None and not callable(rewrite)):
        return 0
    changed = [
        (msg, before) for msg, before in zip(batch, contents_before)
        if msg.get(_DB_PERSISTED_MARKER) and msg.get("role") == "tool" and msg.get("content") != before]
    if not changed:
        return 0
    rows = [(_db_flush_row(agent, {**msg, "content": before}, False), _db_flush_row(agent, msg, False))
            for msg, before in changed]  # sidecar-exempt: rows the store compares; its rewrite clears the stored sidecar
    from persistence.core.errors import PruneRowUnresolved, TurnLeaseLost
    lease = dict(turn_lease_holder=getattr(agent, "_active_session_turn_lease_holder", None),
                 turn_lease_ttl_seconds=getattr(agent, "_active_session_turn_lease_ttl_seconds", 300.0) or 300.0)
    try:
        with _persist_lock(agent):
            if store is not None:
                from agent.conversation_compression_archive import held_message
                from persistence.conversation.messages import PrunedRowChange
                result = store.messages.rewrite_pruned_rows(session_id, [
                    PrunedRowChange(held_message(original), NewMessage.from_live(replacement),
                                    NewMessage.from_live(original))
                    for original, replacement in rows], **lease)
                for (_original, replacement), snapshot in zip(rows, result.snapshots):
                    if snapshot is not None:
                        replacement[DB_ROW_SNAPSHOT] = snapshot
                written = result.rewritten
            else:
                assert callable(rewrite)
                written = rewrite(session_id, rows, **lease)
    except TurnLeaseLost as exc:  # another writer owns the turn
        logger.info("Tool-result rewrite not persisted; the stored row keeps the full body: %s", exc)
        return 0
    except PruneRowUnresolved as exc:  # archived, or another writer's row: replay will not send these bytes
        logger.warning("Tool-result rewrite not persisted; no live row holds the replaced body: %s", exc)
        content_refs = _db_flush_fork_state(agent)[1]
        if len(changed) == 1 and (row_id := changed[0][0].get("_db_persisted_row_id")) in content_refs:
            content_refs[row_id] = changed[0][0].get("content")  # a retry on every later flush would match nothing either
        return 0
    except Exception as exc:  # health: allow BLE001 -- a store failure must not fail the turn; the row keeps its body
        logger.warning("Tool-result rewrite not persisted: %s", exc)
        return 0
    _row_ids, content_refs, _repersisted = _db_flush_fork_state(agent)
    for (msg, _before), (_original, replacement) in zip(changed, rows):
        if written and (row_id := msg.get("_db_persisted_row_id")) in content_refs:
            content_refs[row_id] = msg.get("content")  # the row holds these bytes now; the flush must not rewrite it again
        if isinstance(replacement.get(DB_ROW_SNAPSHOT), str):
            msg[DB_ROW_SNAPSHOT] = replacement[DB_ROW_SNAPSHOT]
    return int(written)


def _db_flush_collect(agent, messages: list[dict], conversation_history: Optional[list[dict]],
                      replay_history: bool = False):
    """Scan for un-flushed messages; returns ``(rows, msgs)`` to write in one transaction. ``replay_history``
    (session-row heal) writes the history prefix again instead of stamping it as already durable."""
    seed_ids = _db_flush_seed_ids(agent)
    history_ids = {id(item) for item in (conversation_history or []) if isinstance(item, dict)}
    ov_idx = getattr(agent, "_persist_user_message_idx", None)
    # Also match the staged CLI dict by identity — the close safety-net may flush a shortened snapshot whose
    # turn index refers to the full history.
    pending_cli_message = getattr(agent, "_pending_cli_user_message", None)
    batch_rows: list[dict[str, Any]] = []
    batch_msgs: list[dict] = []
    tool_uid_owners: dict = {}  # tool_call_uid_from_history memo; the scanned dicts outlive this loop
    flushed_row_ids, content_refs, repersisted_ids = _db_flush_fork_state(agent)
    # Superseded-turn write gate (/stop, /new, stale-agent eviction — see ``_persist_superseded``): resolved
    # ONCE, fail-open (any error reading it leaves suppression OFF — a dropped real row is data loss, I5).
    try:
        persist_superseded = bool(getattr(agent, "_persist_superseded", False))
    except Exception:
        persist_superseded = False
    # Pairing safety: the assistant(tool_calls) row flushes in a DIFFERENT flush from its tool result within
    # one iteration, so the suppressed-id set lives on the AGENT (lazily, only when superseded) and survives
    # the whole drain (Greptile-B1′).
    suppressed_tool_call_ids: Optional[set] = None
    if persist_superseded:
        suppressed_tool_call_ids = getattr(agent, "_superseded_suppressed_tool_call_ids", None)
        if not isinstance(suppressed_tool_call_ids, set):
            suppressed_tool_call_ids = set()
            agent._superseded_suppressed_tool_call_ids = suppressed_tool_call_ids
    suppressed_superseded_rows = 0
    # Uids proven ours (durable, or reserved for a batch) let the writer skip a re-sent copy; it skips only an
    # ACTIVE row with the same replay payload, checked inside the write transaction.
    store_uids, pending = _db_flush_uid_sets(agent)
    for msg_idx in range(_db_flush_scan_start(agent, messages), len(messages)):
        msg = messages[msg_idx]
        # Append-only flush: a mid-turn persist of scaffolding would commit a synthetic turn the end-of-turn
        # drop cannot un-write. Skip regardless of position.
        # A replay notice is read-time projection, never a result: copies that lost the marker stay unwritten.
        if not isinstance(msg, dict) or _is_ephemeral_scaffolding(msg) or msg.get("_projected_orphan"):
            continue
        uid = message_uid_or_none(msg)
        rewrite_append = None
        if msg.get(_DB_PERSISTED_MARKER):
            if uid is not None:
                store_uids.add(uid)
            # Already durable by marker; the fork may still have stamped a field in place.
            rewrite_append = _db_flush_repersist_in_place(agent, msg, flushed_row_ids, content_refs, repersisted_ids)
            if rewrite_append is None:
                continue
        # Already durable (history copy or caller-seeded): stamp so future flushes skip it.
        is_history = id(msg) in history_ids
        if rewrite_append is None and (
            (is_history and not replay_history) or id(msg) in seed_ids
        ) and not msg.get(_PERSIST_AFTER_ADMISSION_INTERRUPT):
            msg[_DB_PERSISTED_MARKER] = True
            if uid is not None:
                store_uids.add(uid)
            continue
        # Superseded-turn write gate: runs AFTER every "already durable" skip above, so it only ever sees a
        # genuinely NEW row. 🔴 CARVE-OUT (I1): the interrupt-close tail MUST still persist — it is the
        # role-alternation repair and the restart-loop backstop (#45230/#49201/#49243). 🔴 PAIRING (B1): a
        # ``tool`` result is suppressed ONLY when its owning assistant(tool_calls) was also suppressed; an
        # already-durable owner is skipped above and never recorded, so its result lands (no #48879 orphan).
        if persist_superseded and msg.get("finish_reason") != _INTERRUPT_CLOSE_FINISH_REASON:
            if msg.get("role") == "tool":
                if msg.get("tool_call_id") in suppressed_tool_call_ids:
                    suppressed_superseded_rows += 1
                    continue
            elif msg.get("role") == "assistant":
                tcs = msg.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        tcid = (tc.get("id") or tc.get("tool_call_id")) if isinstance(tc, dict) else getattr(tc, "id", None)
                        if tcid:
                            suppressed_tool_call_ids.add(tcid)
                suppressed_superseded_rows += 1
                continue
            else:
                # FAIL-OPEN on any other role: a zombie writes only assistant+tool rows, and dropping a real
                # user message would be data loss (I5). Persist normally; log for diagnosability.
                logger.debug(
                    "persist gate: superseded turn produced an unexpected new %r row for session %s — "
                    "persisting (fail-open)", msg.get("role"), getattr(agent, "session_id", "?"),
                )
        if (getattr(agent, "_hold_silence_reply", False) is True and not is_history
                and msg.get("role") == "assistant" and msg.get("display_kind") is None):
            # Own blank tool tails too: their later content-only CAS repair cannot
            # change presentation metadata. Never claim a redactor's hidden row.
            from agent.reply_delivery import reply_admission
            msg["display_kind"] = "hidden"
            msg["display_metadata"] = {**(msg.get("display_metadata") or {}),
                                       "pending_silence_turn": agent._current_turn_id,
                                       "silence_admission_id": reply_admission.get()}
        if getattr(agent, "_mute_notification_reply", False) and not is_history:
            # Only new rows, never the cached history prefix. Keep evidence/model
            # context intact while transcript pollers omit unsolicited presentation.
            msg["display_kind"] = "hidden"
            msg["display_metadata"] = {**(msg.get("display_metadata") or {}), "notification_category": "diagnostic"}
        if msg.get("role") == "tool" and not msg.get(TOOL_CALL_UID):
            # A result whose call was flushed in an earlier batch: pair it with the uid that assistant row
            # minted (same-batch pairing happens inside the insert).
            if (tool_uid := tool_call_uid_from_history(messages, msg_idx, tool_uid_owners)) is not None:
                msg[TOOL_CALL_UID] = tool_uid
        row = _db_flush_row(agent, msg, ov_idx == msg_idx or msg is pending_cli_message)
        if rewrite_append is not None:
            # The deferred rewrite's row is gone: store exactly the content it would have written. Never
            # marked RESTORED_FROM_STORE: the older row may still be active, and this append must land.
            row["content"] = rewrite_append  # sidecar-exempt: deferred rewrite of a user row
        elif uid is not None and uid in store_uids:
            row[RESTORED_FROM_STORE] = True
            if uid in pending:
                row[TOOL_WRITE_RETRY] = True
        batch_rows.append(row)
        batch_msgs.append(msg)
    if suppressed_superseded_rows:
        logger.info(
            "persist: suppressed %d superseded-turn content row(s) for session %s (turn was /stop'd or "
            "/new'd; interrupt-close tail preserved)", suppressed_superseded_rows, getattr(agent, "session_id", "?"),
        )
    return batch_rows, batch_msgs


def _new_message(row: dict[str, Any]) -> NewMessage:
    """A ``_db_flush_row`` row as the storage interface's ``NewMessage``."""
    return NewMessage(
        role=row["role"], content=row["content"], timestamp=row["timestamp"], tool_calls=tuple(row["tool_calls"] or ()),
        tool_name=row["tool_name"], tool_call_id=row["tool_call_id"], display_kind=row["display_kind"],
        compressed_summary=row["_compressed_summary"], api_content=row["api_content"],
        display_metadata=row["display_metadata"], platform_message_id=row["platform_message_id"],
        observed=row["observed"], effect_disposition=row["effect_disposition"], finish_reason=row["finish_reason"],
        **{key: row[key] for key in _ROW_REASONING_KEYS}, repair_target=row.get("_row_id"),
        db_row_snapshot=row.get(DB_ROW_SNAPSHOT), message_uid=row.get(MESSAGE_UID),
        absorbed_message_uids=tuple(row.get(ABSORBED_MESSAGE_UIDS) or ()), tool_call_uids=row.get(TOOL_CALL_UIDS),
        tool_call_uid=row.get(TOOL_CALL_UID), token_count=row["token_count"],
        restored_from_store=row.get(RESTORED_FROM_STORE) is True, tool_write_retry=row.get(TOOL_WRITE_RETRY) is True,
        origin=row.get(ORIGIN), merged_turn=MERGED_TURN_PREFIX in row)


def _reserve_batch_uids(agent, rows: list[dict], messages: list[dict]) -> None:
    # A commit can outlive its acknowledgement. The request is written alone before its tools run, or
    # together with its results; a retry that does not carry the IDs of that first write inserts a
    # second request, and later results pair with only one of the two.
    tool_batch = any(row["role"] == "tool" or (row["role"] == "assistant" and row["tool_calls"]) for row in rows)
    staged_user = getattr(agent, "_issued_turn_user_uid", None)
    # Turn start can flush accepted input alone, before the first tool request. Only reserve
    # those user rows we own: a caller-supplied uid alone does not establish a retry.
    for row, msg in zip(rows, messages):
        uid = row.get(MESSAGE_UID)
        owned_user = row["role"] == "user" and staged_user == (agent.session_id, uid)
        if not tool_batch and not (owned_user or (row["role"] == "user" and msg.get(_PERSIST_AFTER_ADMISSION_INTERRUPT))):
            return
        if uid and not row.get(RESTORED_FROM_STORE) and not owned_user:
            return
    issued, pending = _db_flush_uid_sets(agent)
    for row, msg in zip(rows, messages):
        if "_row_id" not in row and DB_ROW_SNAPSHOT not in row:
            if row["role"] == "assistant" and not row.get(MESSAGE_UID) and row["tool_calls"]:
                if uids := tool_call_uid_map(msg.get(TOOL_CALL_UIDS), row["tool_calls"]):
                    msg[TOOL_CALL_UIDS] = uids
            row.update(message_identity(msg, with_tool_uids=True))
            if tool_batch and not row.get(RESTORED_FROM_STORE):
                pending.add(row[MESSAGE_UID])
            issued.add(row[MESSAGE_UID])


def _record_turn_output_uids(agent, batch_msgs: list) -> None:
    """Add to ``_current_turn_uids`` the uid of every flushed row this turn produced (it carries the turn's token,
    ``message_metadata.tag_turn_row``), so the turn's output keeps its identity when compaction later summarizes
    the opening row away. History, a separately flushed notice, or another turn's rows carry no such token."""
    turn_uids, token = getattr(agent, "_current_turn_uids", None), getattr(agent, "_current_turn_token", None)
    if isinstance(turn_uids, set) and token:
        turn_uids.update(u for m in batch_msgs if m.get(TURN_TOKEN) == token and (u := message_uid_or_none(m)))


def _db_flush_record_row_ids(agent, batch_rows: list[dict[str, Any]], batch_msgs: list[dict],
                             batch_row_ids: list[Any]) -> None:
    """Fork bookkeeping after a committed batch: positional row-id capture for the in-place re-persist path
    (``_db_persisted_row_id`` on the live dict, ``_flushed_db_row_ids``, tool ``content_refs``)."""
    flushed_row_ids, content_refs, repersisted_ids = _db_flush_fork_state(agent)
    for idx, written in enumerate(batch_msgs):
        row_id = batch_row_ids[idx] if idx < len(batch_row_ids) else None
        if not isinstance(row_id, int) and isinstance(written.get("_row_id"), int):
            # Repaired-in-place rows get no freshly-inserted id but carry their durable one.
            row_id = written["_row_id"]
        if isinstance(row_id, int):
            flushed_row_ids[id(written)] = row_id
            written["_db_persisted_row_id"] = row_id
            if written.get("role") == "tool":
                content_refs[row_id] = written.get("content")
            # Appended already carrying the flag ⇒ durably persisted; no later re-persist needed.
            if written.get("finish_reason") == _INTERRUPT_CLOSE_FINISH_REASON:
                repersisted_ids.add(id(written))
        elif written.get("finish_reason") == _INTERRUPT_CLOSE_FINISH_REASON:
            # Without a row id a later in-place interrupt_close mutation cannot be re-persisted; a lost flag
            # falls back to the old "skip unfinished work" resume. The store returns an id for every
            # row it writes — a miss means a mock/altered API, so make it loud.
            logger.warning(
                "flush: the batch append returned no row id (%r) for an interrupt_close message; "
                "in-place re-persist will be skipped", row_id,
            )


def _db_flush_write(agent, batch_rows: list[dict[str, Any]], batch_msgs: list[dict], messages: list[dict]) -> None:
    """One transaction for the turn's new rows and the session's list recency; markers are stamped only on
    acknowledgement. A write that raises may still have committed; the uids reserved before it stay on the live dicts and in the session uid set, so
    the retry sends the same ids."""
    if not batch_rows:
        return
    from agent.agent_init_session import agent_interface
    guards = {
        "turn_lease_holder": getattr(agent, "_active_session_turn_lease_holder", None),
        "turn_lease_ttl_seconds": getattr(agent, "_active_session_turn_lease_ttl_seconds", 300.0) or 300.0,
        "recompute_last_active": bool(getattr(agent, "session_id", None)),  # list recency, in the same transaction
    }
    batch_row_ids: list[Optional[int]] = []
    with timed(agent, "append_batch"):
        if (store := agent_interface(agent)) is not None:
            _reserve_batch_uids(agent, batch_rows, batch_msgs)
            result = store.messages.append_batch(agent.session_id, [_new_message(row) for row in batch_rows], **guards)
            # Stamp each row with the state the write gave it, as the store's own writer stamps the dicts it takes. A
            # restored row the store skipped (no row address, no snapshot) is only marked durable, as that writer marks it.
            for row, outcome in zip(batch_rows, result.outcomes):
                if (outcome.disposition is RowDisposition.REPAIRED and row.get(RESTORED_FROM_STORE) is True
                        and row.get("_row_id") is None and row.get(DB_ROW_SNAPSHOT) is None):
                    batch_row_ids.append(None)
                    continue
                batch_row_ids.append(int(outcome.id))
                row.update((key, value) for key, value in outcome.as_row_annotation().items() if value is not None)
        else:
            agent._session_db.append_messages_batch(
                session_id=agent.session_id, messages=batch_rows,
                compression_lock_holder=getattr(agent, "_active_compression_lock_holder", None),
                row_ids_out=batch_row_ids, **guards)
    sync_flushed_message_markers(batch_msgs, batch_rows)
    _db_flush_record_row_ids(agent, batch_rows, batch_msgs, batch_row_ids)
    issued, pending = _db_flush_uid_sets(agent)
    for msg in batch_msgs:
        # Only the first acknowledged write may bypass the history guard. A later
        # repair can fold a separately stored follow-up into this live row.
        msg.pop(_PERSIST_AFTER_ADMISSION_INTERRUPT, None)
        msg.pop(PENDING_USER_CONTENT_REWRITE, None)  # an appended rewrite fallback has now landed
        if (uid := message_uid_or_none(msg)) is not None:
            issued.add(uid)
            pending.discard(uid)
    if newest_checkpoint_carrier(batch_msgs, "codex_reasoning_items") >= 0:
        # The insert already rewrote the older rows (SessionDB._drop_shadowed_checkpoint_rows); mirror it on
        # the live transcript so forks/compaction built from memory carry one checkpoint too. Markers stay:
        # the rows are durable exactly as the dicts now read.
        drop_shadowed_checkpoints(messages)


def _db_flush_adopt_compression_tip(agent) -> bool:
    """Adopt the live continuation of a compression-closed session. Same-id tip = no continuation; a tip
    whose row is missing or already ended is not adopted either."""
    from agent.agent_init_session import agent_interface
    old_id, store = agent.session_id, agent_interface(agent)
    try:
        tip = store.lineage.tip(old_id) if store is not None else agent._session_db.get_compression_tip(old_id)
    except Exception as tip_exc:
        logger.warning("compression tip lookup failed for %s: %s", old_id, tip_exc)
        return False
    if not tip or tip == old_id:
        return False
    try:
        tip_row = store.sessions.get(tip) if store is not None else agent._session_db.get_session(tip)
    except Exception:
        tip_row = None
    if tip_row is None or (tip_row.ended_at if store is not None else tip_row.get("ended_at")) is not None:
        return False
    logger.warning("Adopted live compression tip %s for closed session %s; retrying flush once", tip, old_id)
    agent.session_id, agent._flushed_db_message_ids, agent._last_flushed_db_idx = tip, set(), 0
    agent._compression_adoption_failed = False
    return True


def _db_flush_session_row_gone(agent, session_id: Optional[str]) -> bool:
    """True only when ``session_id``'s row is confirmed absent; a failed lookup is not proof."""
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    try:
        return (store.sessions.get(session_id) if store is not None else agent._session_db.get_session(session_id)) is None
    except Exception as lookup_exc:
        logger.warning("session row lookup failed for %s: %s", session_id, lookup_exc)
        return False


def _db_flush_failed(agent, e: Exception, batch_rows: list[dict[str, Any]], adoption_budget: int,
                     messages: list[dict]) -> Optional[str]:
    """Classify a failed flush and name the one retry the caller should take, or None to fail closed.

    ``"adopted"``: a compression-closed session moved onto its live tip. ``"healed"``: the session row was
    deleted under the live agent and has been recreated (unparented for a delegate child whose parent went
    with it); flush markers are reset so the caller replays the full in-memory transcript. Either retry is
    taken at most once (``adoption_budget``)."""
    agent._db_flush_scan_prefix = None  # full re-scan next flush: an exception mid-loop leaves mixed dispositions
    # The only place the SQLite error is visible before it becomes a bare False — classify it so the turn-end
    # explanation names the real cause.
    from agent.agent_init_session import agent_interface
    from persistence import CompressionClosed, StoreQuarantined, StoreReplaced
    from session_rescue import divert_session_transcript_jsonl
    from agent.storage_busy import note_persistence_error
    note_persistence_error(agent, e)
    if agent._last_persistence_error_cause == "session_row_missing":
        # The session row was removed under this live agent (`hermes sessions delete`, the Desktop/web
        # delete, bulk prune, a profile-repair move, an in-place store rebuild — none visible to the
        # cached agent, so the cached `_session_db_created` flag is stale and every later append hits
        # the FK). The deletion already erased the session's message rows with it, so the durable
        # transcript is empty: drop the stale flag, reset the flush markers, and replay the FULL
        # in-memory transcript onto the recreated row — not just the current tail (#123583).
        # The FK class also covers the sessions table's own parent/system-prompt FKs, and create is an
        # upsert: only heal when the row is really gone, or the replay would duplicate a live transcript.
        if adoption_budget <= 0 or not _db_flush_session_row_gone(agent, agent.session_id):
            return None
        _strip_persistence_markers(messages)
        # The durable history prefix is gone with the row: keep a replay pending until a write succeeds, so
        # a failed recreate or a failed retry write can't let a later flush stamp that prefix durable.
        agent._session_row_replay_pending = agent.session_id
        agent._flushed_db_message_ids = set()
        agent._last_flushed_db_idx = 0
        agent._session_db_created = False
        agent._ensure_db_session()
        parent_id = agent._parent_session_id
        if not agent._session_db_created and parent_id and _db_flush_session_row_gone(agent, parent_id):
            # Delegate child whose parent was deleted (cascade): the row's own parent FK would reject every
            # recreate. Create it unparented for this call only; the relay and hooks still use the parent id.
            agent._parent_session_id = None
            try:
                agent._ensure_db_session()
            finally:
                agent._parent_session_id = parent_id
        if not agent._session_db_created:
            # Row creation failed too (transient store trouble): don't append into a guaranteed
            # rollback — keep the batch unmarked so the next flush retries the whole thing. That flush
            # recreates the row up front (no FK error, no heal); the pending replay covers the history prefix.
            logger.warning("Session DB row for %s is missing and could not be recreated; will retry next flush",
                           getattr(agent, "session_id", None))
            return None
        logger.warning("Session DB row for %s was removed under the live agent; recreated it and replaying the transcript",
                       getattr(agent, "session_id", None))
        return "healed"
    if isinstance(e, (StoreReplaced, StoreQuarantined)):
        # A replaced/quarantined handle will not take this batch again — keep it on disk, beside its store.
        try:
            # The CAS digest / adopted row are local repair bookkeeping, not transcript payload.
            divert_session_transcript_jsonl(getattr(agent, "session_id", "") or "",
                                            [{k: v for k, v in r.items() if k not in REPAIR_BOOKKEEPING_FIELDS}
                                             for r in batch_rows],
                                            sessions_dir=agent_interface(agent).scope.profile_dir / "sessions")
        except Exception:
            logger.warning("JSONL divert failed after state.db %s for %s",
                           agent._last_persistence_error_cause, getattr(agent, "session_id", None), exc_info=True)
    if isinstance(e, CompressionClosed):
        # Compression race: another path rotated this session mid-write. Retry exactly once on the live tip; a
        # second closed-parent write fails closed.
        if adoption_budget > 0 and _db_flush_adopt_compression_tip(agent):
            return "adopted"
        agent._compression_adoption_failed = True  # lets the turn explanation name rotation, not full-disk advice
    logger.warning("Session DB append_message failed: %s", e)
    return None


class SessionPersistenceMixin:
    """Session DB flush and trajectory persistence (see module docstring)."""

    def _apply_persist_user_message_override(self, messages: list[dict]) -> None:
        """Rewrite the current-turn user message in place: some paths send an API-only variant that must not
        leak into transcripts or resumed history."""
        idx = getattr(self, "_persist_user_message_idx", None)
        override = getattr(self, "_persist_user_message_override", None)
        timestamp = getattr(self, "_persist_user_message_timestamp", None)
        platform_id = getattr(self, "_persist_user_message_platform_id", None)
        if idx is None or (override is None and timestamp is None and platform_id is None):
            return
        msg = messages[idx] if 0 <= idx < len(messages) else None
        if not (isinstance(msg, dict) and msg.get("role") == "user"):
            return
        if _override_replaces_content(msg, msg.get("content"), override):
            joined = ORIGIN_SPANS in (msg.get("display_metadata") or {})
            parts = _origin_parts_with_override(self, msg) if joined else None
            msg["content"], spans = _turn_override(
                msg, msg.get("content"), override, getattr(self, "_current_turn_message_uid", None))  # sidecar-exempt: user row (checked above)
            if spans:
                msg[MERGED_TURN_SPANS] = spans
            else:
                msg.pop(MERGED_TURN_SPANS, None)
            if joined and spans_of(msg) is None:  # a flush before this already fitted the layout to the stored text
                record_origin_parts(msg, parts)
        if timestamp is not None:
            msg["timestamp"] = timestamp
        if platform_id is not None:  # load-bearing for restart drain-window recovery dedup (has_platform_message_id)
            msg["platform_message_id"] = platform_id

    def _persist_session(self, messages: list[dict], conversation_history: list[dict] | None = None):
        """Save to SQLite on any exit path -> the flush's answer: False when rows could not be written
        (they stay unmarked, so the next flush retries them), None when this agent does not persist.
        Trailing empty-response scaffolding is dropped from the live list; the persist override is
        applied to the DB row only.

        The persist user-message *override* is NOT applied here — it is resolved inside
        ``_flush_messages_to_session_db`` and written only to the DB row, never mutating the live message
        list used by the API call (#48677 is thus closed for every persist caller, not just this one).
        """
        from agent.agent_init_session import agent_interface
        from agent.agent_runtime_helpers import note_turn_persisted
        with _persist_lock(self):
            # Only the scaffolding goes here. Closing a tool tail this uncovers is the exit
            # owner's job (``_close_transcript_tail``, ``abort_turn_on_interrupt``): only it knows
            # the reason to record.
            self._drop_trailing_empty_response_scaffolding(messages)
            self._session_messages = messages
            with timed(self, "flush_messages"):
                saved = self._flush_messages_to_session_db(messages, conversation_history)
            # Drain async token-accounting deltas at every persist point; cheap no-op when nothing queued.
            if (store := agent_interface(self)) is not None:
                with timed(self, "flush_token_counts"):
                    store.usage.flush_usage()
            elif self._session_db is not None:
                with timed(self, "flush_token_counts"):
                    self._session_db.flush_token_counts()
            note_turn_persisted(self)
            return saved

    def _drop_trailing_empty_response_scaffolding(self, messages: list[dict]) -> None:
        """Pop empty-response retry scaffolding from the tail. The
        assistant(tool_calls) / tool rows before it stay: they were saved before the tools ran, so
        dropping them from the live history only makes the model repeat a side effect the durable
        transcript already records."""
        def tail(*keys: str) -> bool:
            return bool(messages) and isinstance(messages[-1], dict) and any(messages[-1].get(k) for k in keys)

        while tail("_empty_recovery_synthetic", "_empty_terminal_sentinel"):
            messages.pop()

    _repair_message_sequence = _forward("agent.session_persistence", "repair_message_sequence_with_origins")

    def _flush_messages_to_session_db(self, messages: list[dict], conversation_history: Optional[list[dict]] = None):
        """Serialize direct and turn-boundary session flushes per agent."""
        # Duck-typed stubs bind only this method (tests/agent/test_persist_platform_message_id.py); fall back
        # to the mixin's own unlocked flush so the real path still runs end to end.
        flush_unlocked = getattr(self, "_flush_messages_to_session_db_unlocked", None)
        if flush_unlocked is None:
            flush_unlocked = SessionPersistenceMixin._flush_messages_to_session_db_unlocked.__get__(self, type(self))
        with _persist_lock(self):
            return flush_unlocked(messages, conversation_history)

    def _flush_messages_to_session_db_unlocked(
        self, messages: list[dict], conversation_history: Optional[list[dict]] = None, _adoption_budget: int = 1,
    ):
        """Persist un-flushed messages to SQLite. Dedup is the intrinsic ``_DB_PERSISTED_MARKER`` on each written
        dict — not positional slices (drift after sequence repair) nor an ``id(msg)`` set (address reuse). The
        persist override touches the written row only. A compression-closed session adopts its live tip and
        retries exactly once.

        Deduplicates via an intrinsic ``_DB_PERSISTED_MARKER`` stamped on each written message dict, so
        repeated calls (from multiple exit paths) only write truly new messages — preventing the
        duplicate-write bug (#860) without relying on positional slices that can drift after
        message-sequence repair, and without a retained ``id(msg)`` set that CPython could alias onto a
        freed-then-reused address (#50372). The ``_flushed_db_message_ids`` attribute is now only a one-shot
        seed (translated to markers, then cleared each flush), not a persisted set.
        """
        # Persistence-isolated agents (background review fork) share the parent's session_id for cache warmth;
        # a write here would land the curator's turn in the user's real history.
        if getattr(self, "_persist_disabled", False) or not self._session_db:
            return None
        batch_rows: list[dict[str, Any]] = []
        try:
            if not self._session_db_created:  # retry row creation if the earlier attempt failed transiently
                self._ensure_db_session()
            # getattr: object.__new__ test agents flush without running AIAgent init.
            replay = getattr(self, "_session_row_replay_pending", None) == self.session_id
            with timed(self, "collect"):
                batch_rows, batch_msgs = _db_flush_collect(self, messages, conversation_history, replay)
            with timed(self, "write"), _origin_spans_apart(self, batch_rows, batch_msgs):
                _db_flush_write(self, batch_rows, batch_msgs, messages)
            _store_opener_mark(self, messages)
            _record_turn_output_uids(self, batch_msgs)
            self._session_row_replay_pending = None
            # Markers are now the sole truth; reset the one-shot seed so no id() outlives this flush.
            self._flushed_db_message_ids = set()
            self._last_flushed_db_idx = len(messages)
            # Snapshot for the bounded scan — only on full success, so a partial list is never treated as settled.
            self._db_flush_scan_prefix = messages[:]
            return True
        except Exception as e:
            retry = _db_flush_failed(self, e, batch_rows, _adoption_budget, messages)
            if retry is None:
                return False
            # After a heal the pending replay re-sends the history prefix instead of stamping it durable.
            return self._flush_messages_to_session_db_unlocked(messages, conversation_history, _adoption_budget=0)

    def _get_messages_up_to_last_assistant(self, messages: list[dict]) -> list[dict]:
        """Messages before the last assistant turn (rollback point for a malformed final answer); all if none."""
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "assistant":
                return messages[:i]
        return messages.copy()

    _format_tools_for_system_message = _forward("agent.system_prompt", "format_tools_for_system_message")
    _convert_to_trajectory_format = _forward("agent.agent_runtime_helpers", "convert_to_trajectory_format")

    def _save_trajectory(self, messages: list[dict[str, Any]], user_query: str, completed: bool):
        """Save conversation trajectory to JSONL file."""
        from tools.context import host_feature_enabled
        if not self.save_trajectories or not host_feature_enabled("trajectory_export"):
            return  # hosted: no host file for a tenant's transcript
        trajectory = self._convert_to_trajectory_format(messages, user_query, completed)
        _save_trajectory_to_file(trajectory, self.model, completed)

    _extract_api_error_context = _forward_static("agent.agent_runtime_helpers", "extract_api_error_context")
    _dump_api_request_debug = _forward("agent.agent_runtime_helpers", "dump_api_request_debug")
