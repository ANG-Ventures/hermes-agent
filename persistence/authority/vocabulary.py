"""The authority family's shared vocabulary: the admission digest and the constants admissions, workers and the gateway agree on.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

__all__ = [
    "ADMISSION_QUEUE_MAX",
    "ADMISSION_WAKE_MAX",
    "ADMITTED_REQUEST_CONFLICT",
    "AUTHOR_KINDS",
    "CRON_PRINCIPAL_ID",
    "CRON_REQUEST_PREFIX",
    "DIGEST_KEY_PREFIX",
    "LEGACY_CREATION_SOURCES",
    "LEGACY_LOCAL_SOURCES",
    "NOT_CLIENT_LABELS",
    "REPLY_SURFACES",
    "RETRY_HORIZON_S",
    "STEERING",
    "OwnerRule",
    "admission_fingerprint",
    "retry_input",
    "unnamed_input",
]

#: Queued inputs one session holds; ``admit`` refuses the next with ``queue_full``.
ADMISSION_QUEUE_MAX = 32

#: Queued wakes one session holds beside those (``AdmissionFacts.is_wake``); neither side counts the other's rows.
ADMISSION_WAKE_MAX = 8

#: Who wrote an input (``AdmissionFacts.author_kind``; the ``admission_facts`` CHECK set).
AUTHOR_KINDS = frozenset({"person", "wake", "goal", "cron", "api", "plugin", "resume"})

#: A wake whose ``coalesce_key`` starts so carries the wakes past the limit: never counted, never refused by it.
DIGEST_KEY_PREFIX = "digest:"

#: The field and detail of the one ``admission_conflict`` that proves the request was already admitted: this principal's request id on this target holds an admission with another payload. Every other conflict (route, binding, lineage) carries no such proof, so a client tells them apart by this field.
ADMITTED_REQUEST_CONFLICT = {"field": "request_id", "detail": "this request id was already admitted with another payload"}

#: The outcome of a queued admission handed to its FIFO's running claim, bound to that claim's ``(owner_epoch, generation)`` until it settles ``steered``, ``interrupted`` or back to ``queued``.
STEERING = "steering"

#: The scheduler's principal and the prefix of its request ids (``cron:<job>:<execution>``).
CRON_PRINCIPAL_ID = "cron-owner"
CRON_REQUEST_PREFIX = "cron:"

#: Local surfaces whose unrouted rows are owner history the native resume adopts.
LEGACY_LOCAL_SOURCES = frozenset({"cli", "tui", "gui", "desktop", "oneshot", "tool", "acp"})

#: Legacy labels that are not creation sources of their own.
LEGACY_CREATION_SOURCES = {"desktop": "gui"}

#: Labels a routeless row can carry that never name a chat app: automation and recovery rows, a retired platform, and a third-party WebUI that runs its own agent on this store (its rows stay read-only).
NOT_CLIENT_LABELS = frozenset({"cron", "subagent", "kanban", "bot_room", "a2a", "webhook", "api_server", "import", "recovered",
                               "curator", "batch", "homeassistant", "webui", "local", "unknown"})


@dataclass(frozen=True, slots=True)
class OwnerRule:
    """The host data the owner rule reads (``session_rules.legacy_local.same_owner``): the host owner's own OS subject (``uid:<n>`` / ``sid:<sid>``), the dashboard sign-in providers whose stamps name that owner, and the labels of every messaging platform Hermes ships (a routeless row under one is no client app's chat). The caller builds it; operations that compare a stored owner take it as data."""

    host_subject: str
    login_providers: frozenset[str]
    messaging_labels: frozenset[str]

#: Exact-retry horizon: a retry within it gets the byte-exact settled reply; sweep tombstones age out after it.
RETRY_HORIZON_S = 7 * 86400


def admission_fingerprint(*, canonical_target: str, payload: Any) -> str:
    """Canonical payload identity after authorization and immutable media capture."""
    encoded = json.dumps(
        {"target": canonical_target, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(encoded).hexdigest()


REPLY_SURFACES = frozenset({"desktop", "cli", "tui"})
_NATIVE_NOTES = frozenset({"written", "one_message", "delivery_id", "sent", "inbound_record"})


def retry_input(payload: Any) -> Any:
    """An upgrade between send and retry can change both the owner's client stamp and the
    negotiated reply format. Keep the first admission's values but omit both from its digest.
    So is the client's name for the turn: the store may have dropped it (``unnamed_input``).
    HUD and live voice carry distinct user intent and still participate in the comparison."""
    # Only the server labels API user history. In particular, relay_metadata
    # and nested content are client input, even when they contain an origin.
    turn = payload.get("api_turn_v1") if isinstance(payload, dict) else None
    if isinstance(turn, dict) and isinstance(turn.get("history"), list):
        history = [
            {key: value for key, value in row.items() if key != "origin"}
            if isinstance(row, dict) and row.get("role") == "user" and row.get("origin") == "client"
            and "content" in row and row.get("display_kind") != "route_note" else row
            for row in turn["history"]
        ]
        payload = {**payload, "api_turn_v1": {**turn, "history": history}}
    # Who wrote which part of the text, whether it is one message, what its adapter names the delivery by, which
    # messages it joins and the adapter's record of the sender: the gateway's own notes, absent from a row an earlier build committed.
    native = payload.get("native_text_v1") if isinstance(payload, dict) else None
    if isinstance(native, dict) and not native.keys().isdisjoint(_NATIVE_NOTES):
        payload = {**payload, "native_text_v1": {key: value for key, value in native.items()
                                                 if key not in _NATIVE_NOTES}}
    cli = payload.get("cli_turn_v1") if isinstance(payload, dict) else None
    if isinstance(cli, dict) and "host_prompt" in cli:
        cli = {key: value for key, value in cli.items() if key != "host_prompt"}
        payload = {key: value for key, value in payload.items() if key != "cli_turn_v1"} | ({"cli_turn_v1": cli} if cli else {})
    surface = payload.get("surface_v1") if isinstance(payload, dict) else None
    if not isinstance(surface, dict) or not surface:
        return payload
    rest = {key: value for key, value in surface.items() if key not in ("client", "client_turn_id")}
    if rest.get("surface") in REPLY_SURFACES:
        del rest["surface"]
    return {key: value for key, value in payload.items() if key != "surface_v1"} | ({"surface_v1": rest} if rest else {})


def unnamed_input(payload: Any) -> Any:
    """``payload`` without the client's name for the turn (``surface_v1.client_turn_id``), which belongs only
    to a run that starts from this input: one admitted behind other pending input is stored without it."""
    surface = payload.get("surface_v1") if isinstance(payload, dict) else None
    if not isinstance(surface, dict) or "client_turn_id" not in surface:
        return payload
    rest = {key: value for key, value in surface.items() if key != "client_turn_id"}
    return {key: value for key, value in payload.items() if key != "surface_v1"} | ({"surface_v1": rest} if rest else {})
