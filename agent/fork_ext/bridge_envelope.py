"""The conversation envelope for a bridge: the ids and kinds the harness holds for each message of a request.

A bridge (a provider profile with ``owns_transcript``) resumes its own copy of the conversation and has to know which
rows of the request it already has. ``hermes_conversation`` v1 says so by id. The other side is ``parseEnvelope`` in
claude-bpx ``bridge/src/harnessEnvelope.js``; the format is section 4.1 of its docs/ontology B1 note.

``request_identity`` puts a row's ids on its request copy, the fold in ``drop_thinking_only_and_merge_users`` keeps
them true, and ``request_envelope`` reads them off the final message list. A request the envelope cannot describe in
full gets none and is counted by reason: a partial one would tell the bridge something false.

Chat wire only: the Messages converter moves the system prompt out and folds tool results into one message, so rows
made from the chat list do not fit that body.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import logging
import os
import re
import secrets
import threading
from typing import Any, Mapping, Optional

from agent.message_metadata import INFLIGHT_TASK_RESTATEMENT, REQUEST_IDENTITY, reply_call_id, without_request_identity
from agent.message_sanitization import is_interrupt_close_row, provider_owns_transcript
from agent.prompt_cache_scope import inherited_conversation_id, own_conversation_id
from persistence.conversation.messages import CONTENT_REFUSED_DISPLAY_KIND
from session_rules.origin import HUMAN, known_origin, spans_of
from session_rules.turns import (
    ABSORBED_MESSAGE_UIDS, COMPRESSED_SUMMARY_METADATA_KEY, MESSAGE_UID, ORIGIN, STEER_DISPLAY_KIND, TOOL_CALL_UID,
    TOOL_CALL_UIDS, message_uid_or_none, stamp_message_uid, uid_list,
)

logger = logging.getLogger(__name__)

# The body key, and the context value ``build_api_kwargs_extras`` receives.
ENVELOPE_KEY = "hermes_conversation"

_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_BRANCH_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_UID_RE = re.compile(r"[0-9a-f]{32}")
_OWNER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_NO_ROW_ROLES = ("system", "developer")

# ``display_kind`` of a user row that still holds a person's words, and of an assistant row the model wrote.
_HUMAN_DISPLAY_KINDS = (None, "", STEER_DISPLAY_KIND, "skill_invocation", CONTENT_REFUSED_DISPLAY_KIND)
_MODEL_DISPLAY_KINDS = (None, "", "hidden", "confab_notice", CONTENT_REFUSED_DISPLAY_KIND)
# Origins of a row, or of a part of a joined one, that may hold a person's words; unknown counts as theirs.
_PERSON_ORIGINS = HUMAN | {"client", None}

_skipped: Counter[str] = Counter()
_skipped_lock = threading.Lock()


class _NoEnvelope(Exception):
    """This request gets no envelope; ``args[0]`` is the reason it is counted under."""


def skipped_envelopes() -> dict[str, int]:
    """Bridge requests of this process that went without an envelope, by reason."""
    with _skipped_lock:
        return dict(_skipped)


def _skip(reason: str) -> None:
    with _skipped_lock:
        _skipped[reason] += 1
        count = _skipped[reason]
    logger.log(logging.INFO if count == 1 else logging.DEBUG, "bridge envelope left out: %s (%d so far)", reason, count)


# ── rows ─────────────────────────────────────────────────────────────────────────────────────


def _user_kind(message: Mapping[str, Any]) -> str:
    from agent.conversation_compression_scaffolding import has_scaffolding_flag

    # A joined row answers from its parts: a store written before the join reached the column kept the first part's.
    origins = {origin for origin, _uid, _length in spans_of(message) or ()} or {known_origin(message.get(ORIGIN))} - {None}
    if origins:
        return ("human" if origins & _PERSON_ORIGINS
                else "compaction_summary" if "summary" in origins else "harness_notice")
    metadata = message.get("display_metadata")
    if (has_scaffolding_flag(dict(message)) or message.get("_length_continuation_nudge")
            or (isinstance(metadata, Mapping) and metadata.get(INFLIGHT_TASK_RESTATEMENT))):
        return "harness_notice"
    return "human" if message.get("display_kind") in _HUMAN_DISPLAY_KINDS else "harness_notice"


def row_kind(message: Mapping[str, Any]) -> str:
    """The envelope kind of a stored row, from its fields only, never from its text."""
    if message.get("role") == "tool":
        return "tool_result"
    if message.get(COMPRESSED_SUMMARY_METADATA_KEY):
        return "compaction_summary"
    if message.get("role") != "assistant":
        return _user_kind(message)
    if is_interrupt_close_row(message):
        return "interrupt_close"
    return "model" if message.get("display_kind") in _MODEL_DISPLAY_KINDS else "harness_notice"


def request_identity(message: Mapping[str, Any]) -> dict[str, Any]:
    """What the envelope needs of a stored row, for its request copy (``REQUEST_IDENTITY``)."""
    kept = {key: message[key] for key in (MESSAGE_UID, ABSORBED_MESSAGE_UIDS, TOOL_CALL_UIDS, TOOL_CALL_UID)
            if message.get(key)}
    return {**kept, "kind": row_kind(message), "call_id": reply_call_id(message)}


def attach_identity(agent: Any, copied: dict[str, Any], message: Mapping[str, Any]) -> None:
    """Put *message*'s ids on its request copy. A row they cannot be read from costs the envelope, not the request."""
    try:
        copied[REQUEST_IDENTITY] = request_identity(message)
    except Exception as exc:  # health: allow BLE001 -- the ids are advice to the bridge; the request goes out without them
        _identity_failed(agent, exc)


def _identity_failed(agent: Any, exc: Exception) -> None:
    """Mark the request being built (``prepare_rows`` clears the mark), so that it is counted once as ``error``."""
    if getattr(agent, "_bridge_identity_failed", False) is not True:
        agent._bridge_identity_failed = True
        logger.warning("bridge envelope: a row's ids could not be read", exc_info=exc)


def _call_uids(value: Any) -> dict[str, Any]:
    """The stored ``{provider call id: uid or uids}`` map without holes (an occurrence stored before uids existed)."""
    out: dict[str, Any] = {}
    for call_id, uids in value.items() if isinstance(value, Mapping) else ():
        if isinstance(uids, list):
            uids = [uid for uid in uids if _is(_UID_RE, uid)]
        if uids and (isinstance(uids, list) or _is(_UID_RE, uids)):
            out[call_id] = uids
    return out


def _is(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _row(index: int, message: Any) -> dict[str, Any]:
    ids = message.get(REQUEST_IDENTITY) if isinstance(message, Mapping) else None
    if not isinstance(ids, Mapping):
        raise _NoEnvelope("no_uid")
    uid = ids.get(MESSAGE_UID)
    absorbed = [other for other in uid_list(ids.get(ABSORBED_MESSAGE_UIDS)) if other != uid]
    if not all(_is(_UID_RE, value) for value in (uid, *absorbed)):
        raise _NoEnvelope("no_uid")
    call_uid = ids.get(TOOL_CALL_UID)
    return {
        "i": index, "uid": uid, "kind": ids["kind"], "absorbed": absorbed,
        "call_id": ids["call_id"] if ids["kind"] == "model" else None,
        "tool_call_uids": _call_uids(ids.get(TOOL_CALL_UIDS)),
        "tool_call_uid": call_uid if _is(_UID_RE, call_uid) else None,
    }


def _rows_needed(messages: Any) -> list[int]:
    return [i for i, m in enumerate(messages) if not (isinstance(m, Mapping) and m.get("role") in _NO_ROW_ROLES)]


# ── branch ───────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _ForkPoint:
    """Made once per agent with a parent, at its first request: its own nonce and the last row it shares."""

    nonce: str
    parent_message_uid: Optional[str]


def _uid_before(agent: Any, messages: list, user_idx: Any) -> Optional[str]:
    """The uid of the last row before the agent's own user row at *user_idx*, else None."""
    if not isinstance(user_idx, int) or not 0 <= user_idx < len(messages):
        return None
    row = messages[user_idx]
    held = [message_uid_or_none(row), *uid_list(row.get(ABSORBED_MESSAGE_UIDS))]
    own = getattr(agent, "_current_turn_message_uid", None)
    if own in held[1:]:  # the repair folded the fork's prompt into the parent's last user row
        return held[held.index(own) - 1]
    return message_uid_or_none(messages[user_idx - 1]) if user_idx else None


def prepare_rows(agent: Any, messages: list, user_idx: Any) -> None:
    """Before the request copy is made: fix a fork's branch point, and give the rows of a fork that never saves
    (``_persist_disabled``) the uid a save would have minted. The branch point comes first, so that a uid minted
    here is never reported as one of the parent's. A failure costs the envelope, not the request."""
    agent._bridge_identity_failed = False
    try:
        _prepare_rows(agent, messages, user_idx)
    except Exception as exc:  # health: allow BLE001 -- the ids are advice to the bridge; the request goes out without them
        _identity_failed(agent, exc)


def _prepare_rows(agent: Any, messages: list, user_idx: Any) -> None:
    if inherited_conversation_id(agent) and not isinstance(getattr(agent, "_bridge_fork_point", None), _ForkPoint):
        agent._bridge_fork_point = _ForkPoint(secrets.token_hex(6), _uid_before(agent, messages, user_idx))
    if (getattr(agent, "_persist_disabled", False) is True
            and provider_owns_transcript(getattr(agent, "provider", None), getattr(agent, "model", None))):
        for message in messages:
            stamp_message_uid(message)


def _fork_kind(agent: Any) -> Optional[tuple[str, str]]:
    """``(kind, branch id)`` of a fork, ``("main", "")`` for a delegated child on its own history, else None."""
    from agent.plugin_session_fork import PLUGIN_FORK_TASK
    from agent.side_question_request import SIDE_QUESTION_ORIGIN

    point = getattr(agent, "_bridge_fork_point", None)
    nonce = point.nonce if isinstance(point, _ForkPoint) else ""
    suffix = getattr(agent, "_bridge_route_suffix", None) or ""
    if suffix == "review":
        return "review", f"review-{nonce}"
    if suffix.startswith("fork-"):
        return "fork", suffix.removeprefix("fork-")
    if getattr(agent, "_memory_write_origin", None) == SIDE_QUESTION_ORIGIN:
        return "side_question", f"{SIDE_QUESTION_ORIGIN}-{nonce}"
    if getattr(agent, "_prompt_cache_fork_tag", None) == PLUGIN_FORK_TASK:
        return "aux", f"{PLUGIN_FORK_TASK}-{nonce}"
    if getattr(agent, "_delegate_depth", 0) > 0 and getattr(agent, "_inherit_mode", None) != "fork":
        return "main", ""
    return None


def _branch(agent: Any) -> tuple[str, dict[str, Any]]:
    """``(conversation id, branch)``. An agent with a parent that fits no known fork is never sent as ``main``: it
    would share its parent's record on the bridge."""
    parent = inherited_conversation_id(agent)
    fork = _fork_kind(agent)
    if parent is None and (fork is None or fork[0] == "main"):
        fork = ("main", "")
    if fork is None or (fork[0] != "main" and parent is None):
        raise _NoEnvelope("unknown_branch")
    kind, branch_id = fork
    if kind == "main":
        return own_conversation_id(agent), {
            "kind": "main", "branch_id": None, "parent_conversation_id": None, "parent_message_uid": None}
    point = getattr(agent, "_bridge_fork_point", None)
    if not isinstance(point, _ForkPoint) or not _is(_BRANCH_ID_RE, branch_id):
        raise _NoEnvelope("unknown_branch")
    uid = point.parent_message_uid
    return parent or "", {"kind": kind, "branch_id": branch_id, "parent_conversation_id": parent,
                          "parent_message_uid": uid if _is(_UID_RE, uid) else None}


def _purpose(agent: Any, branch_kind: str) -> str:
    if branch_kind == "review" or getattr(agent, "_memory_write_origin", None) == "background_review":
        return "review"
    if branch_kind == "aux":
        return "other"
    if getattr(agent, "_delegate_depth", 0) > 0:
        return "delegate"
    if getattr(agent, "platform", None) == "cron":
        return "cron"
    from hermes_cli.kanban_identity import inherited_card

    return "kanban" if inherited_card() else "chat"  # a label: also for a script that entered no execution


def _owner() -> Optional[str]:
    from hermes_cli.profiles import get_active_profile_name

    name = get_active_profile_name()
    return name if _is(_OWNER_RE, name) else None


# ── the request ──────────────────────────────────────────────────────────────────────────────


def _build(agent: Any, messages: list) -> dict[str, Any]:
    if getattr(agent, "_bridge_identity_failed", False) is True:
        raise _NoEnvelope("error")
    rows = [_row(i, messages[i]) for i in _rows_needed(messages)]
    conversation_id, branch = _branch(agent)
    if not _is(_CONVERSATION_ID_RE, conversation_id):
        raise _NoEnvelope("no_conversation_id")
    return {
        "v": 1, "conversation_id": conversation_id, "segment_id": getattr(agent, "session_id", None) or None,
        "turn_id": None,  # until the harness defines one (design note G1)
        "branch": branch, "owner": _owner(), "purpose": _purpose(agent, branch["kind"]), "messages": rows,
    }


def request_envelope(agent: Any, messages: list) -> Optional[dict[str, Any]]:
    """The envelope of a chat request to a bridge whose body will hold *messages*, or None (counted)."""
    try:
        return _build(agent, messages)
    except _NoEnvelope as exc:
        _skip(exc.args[0])
    except Exception:  # health: allow BLE001 -- the ids are advice to the bridge; the request goes out without them
        logger.warning("bridge envelope failed", exc_info=True)
        _skip("error")
    return None


def fitted_envelope(envelope: Optional[dict[str, Any]], body_messages: list) -> Optional[dict[str, Any]]:
    """*envelope* when its rows index *body_messages*, the list as the profile left it, else None (counted)."""
    if envelope is None or [row["i"] for row in envelope["messages"]] == _rows_needed(body_messages):
        return envelope
    _skip("messages_changed")
    return None


def leave_out_envelope(agent: Any, messages: list) -> list:
    """*messages* for a wire the rows do not fit: without the ids, and counted when a bridge is behind it."""
    if provider_owns_transcript(getattr(agent, "provider", None), getattr(agent, "model", None)):
        _skip("messages_wire" if agent.api_mode == "anthropic_messages" else "other_wire")
    return without_request_identity(messages)
