"""One plain phrase per reason a reply can come from another route than the expected one.

Every line that names such a reason reads it here: the 🔄 failover line, the "replying on B, not A" chat
line, the fallback notice, the kanban handback and the note the model reads. A phrase is for a reader who
does not know our set-up: no lane, sub, pool or door, no internal token, and never the name of a seat, a
route or a card (owner ruling 2026-10-17). ``tests/agent/test_route_change_contract.py`` holds every
``FailoverReason`` and every relay refusal reason to that.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from agent.error_classifier import FailoverReason
from agent.kanban_turn_recovery import STORAGE_BUSY_REASON

_R = FailoverReason
FAILOVER_PHRASES: Mapping[FailoverReason, str] = {
    _R.auth: "login refused",
    _R.auth_permanent: "login no longer valid",
    _R.account_blocked: "the account may not use this provider",
    _R.extra_usage_only: "the plan does not cover this request",
    _R.billing: "credit or quota exhausted",
    _R.rate_limit: "rate limit",
    _R.upstream_rate_limit: "rate limit",
    _R.upstream_blocked: "a network filter blocked the request",
    _R.pool_exhausted: "every account is out of quota",
    _R.pool_stalled: "the provider stopped answering partway",
    _R.relay_draining: "our own servers were restarting",
    _R.relay_door_down: "our own servers were not answering",
    _R.session_busy: "this chat's previous turn was still running",
    _R.pin_refused: "pinned seat unavailable",
    _R.region_blocked: "the provider does not serve this region",
    _R.overloaded: "provider overloaded",
    _R.server_error: "provider error",
    _R.timeout: "connection dropped",
    _R.stream_parse: "the provider sent a garbled reply",
    _R.ssl_cert_verification: "the provider's security certificate was not accepted",
    _R.decode_error: "the provider sent an unreadable reply",
    _R.context_overflow: "the conversation is too long for the model",
    _R.body_too_large: "request too large",
    _R.payload_too_large: "request too large",
    _R.image_too_large: "image too large",
    _R.image_corrupt: "the provider could not read an image",
    _R.model_not_found: "model not found",
    _R.endpoint_not_found: "nothing answers at the provider's configured address (base URL)",
    _R.provider_policy_blocked: "provider policy blocked the request",
    _R.data_policy_denied: "the data may only go to a provider that does not train on it",
    _R.content_policy_blocked: "safety refusal",
    _R.guardrail_blocked: "a provider safety rule blocked the request",
    _R.model_entitlement: "the account may not use this model",
    _R.incomplete_response: "the model gave no answer",
    _R.format_error: "the provider rejected the request's format",
    _R.lane_incapable: "this route cannot serve this request",
    _R.malformed_conversation: "the provider rejected the conversation's format",
    _R.role_alternation: "the provider rejected the order of the messages",
    _R.invalid_encrypted_content: "the provider rejected the saved reasoning",
    _R.multimodal_tool_content_unsupported: "the model cannot take images from tools",
    _R.reasoning_mandatory: "the model does not allow reasoning to be off",
    _R.reasoning_configuration: "the model rejected the reasoning setting",
    _R.thinking_signature: "the provider rejected the saved reasoning",
    _R.long_context_tier: "the plan does not cover a conversation this long",
    _R.oauth_long_context_beta_forbidden: "the plan does not cover a conversation this long",
    _R.llama_cpp_grammar_pattern: "the model server rejected a tool's format",
    _R.unknown: "unexplained provider failure",
}
UNEXPLAINED = FAILOVER_PHRASES[_R.unknown]

# The failure classes of ``fallback_events`` that are not also a ``FailoverReason`` value, and ``connect_failed``:
# a connection that was never made ("connection dropped" is only for one that was).
CLASS_PHRASES: Mapping[str, str] = {
    "rate_upstream": "rate limit",
    "quota_seat": "seat out of quota",
    "quota_model": "model out of quota",
    "pool_pressure": "our own servers had no free seat",
    "conn": "connection dropped",
    "connect_failed": "could not connect",
    "refusal": "safety refusal",
}

CONNECT_FAILED = CLASS_PHRASES["connect_failed"]

# Labels composed with the model's name: ``<model> is out of quota ...``, ``<model> usage exhausted · 7d limit``.
MODEL_OUT = "is out of quota on every account, other models unaffected"
USAGE_OUT = "usage exhausted"

# What the note says where the chat line holds a model's name or somebody's own words.
MODEL_OUT_NOTE = "the expected model is out of quota, other models are not"
LOCAL_REFUSAL_NOTE = "our own check refused the request before it was sent"
SCOPE_NOTES: Mapping[str, str] = {
    "credits": "out of credits",
    "byok": "rate limit on the upstream provider's own key",
    "upstream": "rate limit at the provider's own upstream",
    "platform": "rate limit on your key",
}

# Labels of the 🔄 line in our own set-up's words, as the chat's "replying on B, not A" line says them.
LABEL_PHRASES: Mapping[str, str] = {
    "relay busy": "our own servers had no free seat",
    "relay unavailable": "our own servers had no usable account",
    "relay quota exhausted": "every account is out of quota",
    "relay transport unavailable": "our own servers could not reach any account",
    "relay deadline": "our own servers ran out of time",
    "session demoted": "the provider session had to be restarted",
    "upstream overloaded": FAILOVER_PHRASES[_R.overloaded],
}

# ``pinned sub unavailable: <reason>``, each read after "pinned seat". The keys are a copy of claude-pool's
# ``relay_outcome.PIN_REFUSAL_REASONS``; a reason added there needs its phrase here.
PIN_REFUSAL_PHRASES: Mapping[str, str] = {
    "attempted": "was already tried for this request",
    "bridge_mode_off": "cannot run this kind of session right now",
    "capacity": "is at the provider's capacity limit",
    "drain": "is set aside for maintenance",
    "fable_drained": "has used up its weekly Fable limit",
    "fable_reserved": "is keeping the rest of its week for Fable",  # refuses non-Fable calls only
    "ineligible": "cannot take requests right now",
    "integrity": "is resting after broken replies",
    "quota_model": "is out of quota for this model only",
    "quota_seat": "is out of quota for every model",
    "read_timeout": "kept timing out",
    # Three gates on a new account: requests per minute, traffic share, a chat begun elsewhere.
    "throttle": "is held back by its new-account limits",
    "transport": "cannot be reached",
    "unknown": "could not be checked",
    "unknown_sub": "is not set up on our servers",
}
RESERVED_BY_PREFIX = "reserved_by:"  # + the card that holds the seat, which is never shown
PIN_RESERVED = "pinned seat is reserved for other work"

# ``pinned credit key <persona> unavailable: <state>``, each read after "pinned credit key". A copy of
# claude-pool's ``relay_outcome.CREDIT_PIN_REFUSAL_STATES``.
CREDIT_PIN_PHRASES: Mapping[str, str] = {
    "cooldown": "is waiting out a rate limit",
    "credit-low-retry-wait": "is low on credit",
    "exhausted-this-grant": "has used up its credit",
    "no_egress": "has no network path",
    "no_key_file": "is missing on our servers",
    "probe-wait": "is waiting for a credit check",
    "quarantined": "is blocked after a wrong-account answer",
    "unknown-expiry": "has no known credit end date",
    "unknown_persona": "is not set up on our servers",
}
_CREDIT_PIN_RE = re.compile(r"\s*pinned credit key \S+ unavailable: ([\w-]+)", re.IGNORECASE)


def failover_phrase(reason: Any) -> Optional[str]:
    """The phrase of a ``FailoverReason``, its value or a ``fallback_events`` class; None for anything else."""
    key = str(getattr(reason, "value", reason) or "").strip().lower()
    try:
        return FAILOVER_PHRASES[FailoverReason(key)]
    except ValueError:
        return CLASS_PHRASES.get(key)


def credit_pin_state(message: Any) -> Optional[str]:
    """The key state in the credit relay's ``pinned credit key X unavailable: <state>``, else None."""
    m = _CREDIT_PIN_RE.match(str(message or ""))
    return m.group(1).lower() if m else None


def refusal_phrase(row: Mapping[str, Any]) -> Optional[str]:
    """Why the relay refused the pinned seat or credit key of a ledger row, from these tables only; None when
    it refused neither, or for a reason they do not know."""
    pin = str(row.get("pin_refusal") or "").strip().lower()
    if pin.startswith(RESERVED_BY_PREFIX):
        return PIN_RESERVED
    if pin in PIN_REFUSAL_PHRASES:
        return f"pinned seat {PIN_REFUSAL_PHRASES[pin]}"
    state = CREDIT_PIN_PHRASES.get(str(row.get("credit_pin_state") or ""))
    return f"pinned credit key {state}" if state else None


# A child whose turn ended because its step could not be saved (``turn_finalizer``): no provider failed, and the
# child's own text names a process and a write.
STORAGE_BUSY_PHRASE = "the session database stayed busy, so its last step could not be saved"

_PIN_REFUSED_TEXT_RE = re.compile(r"pinned sub unavailable:\s*([\w:]+)", re.IGNORECASE)


def failure_phrase(reason: Any, text: Any = None) -> Optional[str]:
    """Why a call that ended with ``reason`` failed: what the relay said of the pinned seat or credit key when the
    failure's ``text`` holds it, else the phrase of ``reason``. None when ``reason`` is neither a provider failure
    nor a busy session database."""
    if reason == STORAGE_BUSY_REASON:
        return STORAGE_BUSY_PHRASE
    phrase = failover_phrase(reason)
    if phrase != FAILOVER_PHRASES[_R.pin_refused]:
        return phrase
    seat, key = (rx.search(str(text or "")) for rx in (_PIN_REFUSED_TEXT_RE, _CREDIT_PIN_RE))
    return refusal_phrase({"pin_refusal": seat and seat.group(1),
                           "credit_pin_state": key and key.group(1).lower()}) or phrase


# The phrases of this module the model-facing note may carry (``route_identity`` adds the fixed labels of the
# error-code tables): raw provider text never enters it.
NOTE_REASONS = frozenset((
    *FAILOVER_PHRASES.values(), *CLASS_PHRASES.values(), *LABEL_PHRASES.values(), *SCOPE_NOTES.values(),
    PIN_RESERVED, CONNECT_FAILED, MODEL_OUT_NOTE, LOCAL_REFUSAL_NOTE,
    *(f"pinned seat {p}" for p in PIN_REFUSAL_PHRASES.values()),
    *(f"pinned credit key {p}" for p in CREDIT_PIN_PHRASES.values())))
