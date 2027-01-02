"""Fallback-events ledger: one row per harness model/provider route change.

Spec: ~/.hermes/plans/2026-09-25_same-family-fallback-cache-spec.md, Phase 1
(§4.1 trigger classes, §4.7 instrumentation). The ledger is the data source
for the fallback-cache report (`scripts/fallback-cache-report.py`); it does
NOT change any routing, cooldown or restore decision.

Three pieces:

* ``classify_trigger`` — a TOTAL function from the failing call's evidence to
  one of the §4.1 classes. The relay's stated class wins (header
  ``x-relay-error-class`` pre-stream, ``relay_error_class`` in the SSE error
  JSON after HTTP 200); ``upstream_passthrough`` and non-relay providers use
  the text table; novel text is ``unclassified``, never ``quota_model``.
  The status code is evidence of last resort because the relay lies with it
  today (connect timeout sent as 429, pool-wide model cap sent as 503).
* ``stash_api_error`` / ``clear_pending`` — the consume-once evidence slot
  the API-error site fills and a successful call clears, so a reason-less
  failover site still records WHAT failed.
* ``record`` — best-effort insert via the Blackbox plugin (I3: a telemetry
  failure never breaks a turn).

Where the rows live: table ``fallback_events`` in ``<home>/blackbox/turns.db``
(per profile home). ``state/fallback_events.db`` is NOT the store; no code
writes it (a 0-byte file there is a stray). One-line query::

    sqlite3 ~/.hermes/blackbox/turns.db "select datetime(ts,'unixepoch','localtime'),
      kind, trigger_class, from_provider, to_provider, seat, request_ids,
      prompt_tokens, elapsed_s, notice_text from fallback_events order by id desc limit 20"
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, NamedTuple, Optional, Tuple

from agent.route_reasons import credit_pin_state

logger = logging.getLogger(__name__)

TRIGGER_CLASSES = (
    "conn", "pool_pressure", "quota_model", "quota_seat", "rate_upstream",
    "refusal", "auth", "provider_invalid_response", "lane_incapable",
    "no_first_byte_budget", "payload_too_large", "unclassified",
)
# The request is too large for the route (HTTP 413, or the gemini bridge's 413
# body code ``prompt_too_large``). The harness compacts and retries on the SAME
# provider (turn_overflow._recover_payload_too_large); this is not a provider
# fault, so the class is outside every sticky / quota-gate set (t_fdacd530:
# the retry notice read "unclassified error (HTTP 413)").
PAYLOAD_TOO_LARGE_CLASS = "payload_too_large"
_PAYLOAD_TOO_LARGE_CODES = frozenset(("prompt_too_large",))
# The harness cut the attempt itself: the turn's no-first-byte wall budget
# (agent/fallback_wall_budget.py) was spent before any byte arrived. Named from
# the exception, never from text: there is no error response (t_778185f3).
NO_FIRST_BYTE_BUDGET_CLASS = "no_first_byte_budget"
_BUDGET_CUT_EXC = "FallbackWallBudgetExceeded"
# The early cut for a model the relay states it cannot serve (fallback_wall_budget):
# the relay's quota_model, read from its /health + /eligibility answer.
_RELAY_EXHAUSTED_EXC = "RelayModelExhausted"
# OUR bridge/relay refused the request SHAPE for this lane (400
# tui_tools_unsupported / tui_images_unsupported, relay mode_not_allowed):
# named from the body's machine code, never from Anthropic text (t_1ed37625).
LANE_INCAPABLE_CLASS = "lane_incapable"
# A billed response the loop rejected (empty content / invalid shape), named
# from the floor evidence ``stash_response_failure`` stashed (t_d35beb85).
INVALID_RESPONSE_CLASS = "provider_invalid_response"
# Floor site of a billed HTTP-200 refusal (stop_reason=refusal / content_filter),
# stashed by :func:`stash_refusal` so the rider names the seat (t_5d79bfea).
REFUSAL_FLOOR_SITE = "content_filter"
REFUSAL_EXPLANATION_MAX = 80
# Relay-stated classes (spec D2). `upstream_passthrough` defers to the text
# table; anything else unknown is `unclassified`.
_RELAY_CLASSES = frozenset(
    ("conn", "pool_pressure", "quota_model", "quota_seat", "rate_upstream", "auth")
)

ERR_HEAD_MAX = 160
_PENDING_MAX_AGE_S = 900.0

# Ordered text table (§4.1). First match wins; each row is (class, needles).
# Order matters where one message could match two rows: the relay's own
# unreachable / capacity wording is checked before generic "rate limit".
_TEXT_TABLE: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("refusal", ("content_policy", "content policy", "safety refusal")),
    # "Third-party apps now draw from your extra usage" (HTTP 400) is filed
    # under auth on purpose: like a revoked token it is the ACCOUNT refusing
    # this route, with no reset window to wait for. quota_seat/quota_model
    # would arm the sticky quota clock and render "seat quota exhausted",
    # both false. Its own backoff is fallback_policy.same_error_backoff.
    ("auth", ("oauth access token has been revoked", "token has been revoked",
              "invalid x-api-key", "authentication_error", "invalid bearer",
              "unauthorized", "third-party apps now draw from",
              # CLIProxyAPI (cpa) 503 when it holds no credential for the
              # requested upstream ("auth_unavailable: no auth available
              # (providers=kimi, model=kimi-k3)"). Not capacity: nothing to
              # wait out until a credential is loaded (t_ac76e76f).
              "auth_unavailable", "no auth available")),
    # Relay pool-wide model exhaustion (sent as 503) — pool-wide ONLY.
    ("quota_model", ("no eligible sub for the requested model",
                     "this model's budget is capped")),
    # Operator drain is deliberate capacity withholding, not quota.
    ("pool_pressure", ("drained", "draining-for-deploy")),
    # Bridge interactive (TUI) session demotion, HTTP 409 tui_history_diverged
    # (claude-bpx bridge/src/tuiRunner.js). The bridge withdrew this
    # conversation's resident session; it is sticky until the bridge's idle TTL
    # reaps it, so the route is unavailable for this session, not a bad request
    # and not quota (t_693aa2e5: 145 rows/7d rendered "unclassified error").
    ("pool_pressure", ("replayed history no longer matches",)),
    # claude-pool box capacity / interactive-session startup (503s, t_0ff05041).
    # Ahead of conn so "startup deadline" never drifts into a timeout needle.
    ("pool_pressure", ("no free interactive session slot",
                       "cli children concurrently",
                       "did not become ready before the startup deadline")),
    # Pool-wide exhaustion for every model is still pool-wide quota.
    ("quota_model", ("no eligible sub",)),
    ("conn", ("upstream connect timed out", "upstream unreachable",
              "upstream attempt timed out", "pool deadline exceeded",
              "connection error", "connection reset", "connection refused",
              "incompleteread", "incomplete read", "remote end closed",
              "server disconnected", "read timed out", "readtimeout",
              "readerror", "apiconnectionerror", "apitimeouterror",
              "timed out")),
    ("pool_pressure", ("pool at capacity", "burn-in", "burn in",
                       "per-minute ceiling", "newly-activated",
                       "share ceiling", "overloaded", "capacity")),
    # "You're out of extra usage" (HTTP 400, t_f00f05bd) is this seat's
    # overage wall, not a malformed request; the third-party-apps 400 above
    # matches auth first and never reaches this row. The model-cap sentence
    # ("You've reached your Opus 4.5 limit") is matched by _model_cap() in
    # classify_text; a bare "reached your" is not quota: "You've reached your
    # rate limit" is a rate limit (t_67969ec8, Prism #603 65513351dee1).
    ("quota_seat", ("fable limit", "session limit", "5-hour limit",
                    "5 hour limit", "weekly limit", "usage limit",
                    "opus limit", "hit your limit", "out of extra usage")),
    ("rate_upstream", ("exceed your account's rate limit",
                       "exceeded your account's rate limit",
                       "rate limit", "rate_limit", "too many requests",
                       # Google's quota rejection: gemini-bridge 429 "Google answered
                       # 429 RESOURCE_EXHAUSTED ..." rendered "unclassified error"
                       # under a "rate limit" label (t_e6cdb807).
                       "resource_exhausted")),
)

# Relay-synthetic error bodies -> the hop the relay states for them under
# error-class-v2 (claude-pool ``_SYNTHETIC_CLASS``). A lane that does not
# negotiate v2 (claude-dtlr*, claude-btpr) gets the same bytes WITHOUT the
# ``x-relay-error-hop`` header; the body alone names the hop (t_6eddafcd: a
# dlr 504 "upstream attempt timed out" rendered "(hop unknown)"). Exact
# ``error`` strings only: they are the relay's own answers, never upstream text.
RELAY_SYNTHETIC_HOP: Dict[str, str] = {
    "pool at capacity": "relay",
    "upstream connect timed out": "relay->bridge",
    "upstream attempt timed out": "relay->bridge",
    "pool deadline exceeded": "relay->bridge",
    "upstream unreachable on every box": "relay->bridge",
    "upstream unreachable": "relay->bridge",
    "client cancelled": "relay",
    "pool dispatch error": "relay",
    "upstream capacity unavailable for the requested model": "relay",
    "no eligible sub": "relay",
    "confirm probe failed": "relay->bridge",
    "no box could serve /v1/models": "relay->bridge",
}
_RELAY_JSON_RE = re.compile(r'\{\s*"error"\s*:\s*"([^"]{1,120})"\s*\}')


def relay_synthetic_error(body: Any, text: Optional[str] = None) -> Optional[str]:
    """The relay-synthetic ``error`` string of a failed call, else None.

    Reads ``body["error"]`` (a string: the relay's own shape) first, then the
    exception text when it carries the relay's JSON (``HTTP 504:
    {"error":"upstream attempt timed out"}``). Never raises."""
    try:
        cand = None
        if isinstance(body, dict) and isinstance(body.get("error"), str):
            cand = body["error"]
        if cand is None and text:
            m = _RELAY_JSON_RE.search(str(text))
            if m:
                cand = m.group(1)
        if cand is None:
            return None
        cand = cand.strip().lower()
        return cand if cand in RELAY_SYNTHETIC_HOP else None
    except Exception:  # noqa: BLE001
        return None


class CreditLaneCode(NamedTuple):
    """How a fallback row names one credit-lane relay ``error.type`` (t_4c447d32).

    ``trigger_class``: the §4.1 class the code means (documentation; the
    contract test pins it to the vocabulary). It is NOT returned by
    :func:`classify_trigger`, which drives the sticky arm and the quota gate:
    the card is labels-only, and e.g. ``quota_model`` would bench a recovered
    primary for 6 h (Prism 16f26d03b5d4). ``head``: the announce head label (2-3
    words). ``hop``: the leg that failed (``fallback_policy.HOPS``). ``cause``:
    the rider when the message names no seat. ``seat_cause``: the rider when
    it does (``{seat}``, ``{exc}`` = `` (TimeoutError)`` or empty, ``{took}`` =
    `` in 120 s`` or empty, ``{size}`` = ``1.7 MB, `` or empty); None means
    the code never carries a seat and ``cause`` is always used."""

    trigger_class: str
    head: str
    hop: str
    cause: str
    seat_cause: Optional[str] = None


# Every OWN ``error.type`` the credit-lane relay (claude-pool
# ``credit_lane_relay.py`` ``_err(...)``, face claude-elr, :18821) answers with,
# in the Anthropic error shape ``{"type":"error","error":{"type":<code>,...}}``.
# These are the relay's answers, never Anthropic's: before this table every one
# rendered "unclassified error (hop unknown, relay sent no seat)" (2026-11-18
# 21:28, dead-letter 0252b0fcf1). tests/agent/test_fallback_credit_lane_codes.py
# pins it against the relay's list.
_NOT_ANTHROPIC = "(ours, not Anthropic)"
_NOT_VENDOR = "(ours, not the vendor)"
CREDIT_LANE_ERROR_CODES: Dict[str, CreditLaneCode] = {
    # The request was SENT on a seat's key, then the read failed (timeout, reset).
    # Generation may be billed, so the relay does not re-send it.
    "credit_upstream_read_failed": CreditLaneCode(
        "conn", "seat read failed", "proxy→anthropic",
        "relay could not read Anthropic's answer (relay sent no seat), not re-sent",
        "no answer from Anthropic through {seat}{exc}, request was sent, not re-sent"),
    # Our upload of the request body from the Studio to the seat's box did not
    # finish (claude-pool#470): Anthropic never had a complete request.
    "credit_upstream_write_failed": CreditLaneCode(
        "conn", "upload failed", "relay→bridge",
        "our upload to the seat's box did not finish{took} ({size}Studio to box link; "
        "ours, not Anthropic), not re-sent",
        "our upload to {seat} did not finish{took} ({size}Studio to box link; "
        "ours, not Anthropic), not re-sent"),
    # The credit-key ledger was reloaded/rotated while the request was in flight;
    # the relay drops the answer of the stale key.
    "credit_generation_changed": CreditLaneCode(
        "conn", "credit key changed", "relay",
        f"credit key changed mid-request at the relay {_NOT_ANTHROPIC}, not re-sent"),
    # The answer's anthropic-organization-id did not match the ledger org for
    # the key; the relay quarantines that key.
    "credit_org_mismatch": CreditLaneCode(
        "auth", "credit org mismatch", "relay",
        f"answer came from the wrong org {_NOT_ANTHROPIC}, key quarantined",
        f"answer came from the wrong org on {{seat}} {_NOT_ANTHROPIC}, key quarantined"),
    # No credit key left to try (exhausted / rate limited / auth / egress down /
    # none loaded): the lane-wide refusal, like the pool's "no eligible sub".
    "credit_lane_exhausted": CreditLaneCode(
        "quota_model", "no credit key", "relay",
        "no eligible credit key at the relay{why}"),
    # credit-lane.json enabled:false (operator switch).
    "credit_lane_off": CreditLaneCode(
        "pool_pressure", "credits switched off", "relay",
        "credit lane disabled at the relay (credit-lane.json)"),
    # body_refusal: credits do not cover Claude Code requests.
    "credit_lane_cc_body": CreditLaneCode(
        "lane_incapable", "credits refused request", "relay",
        f"credit lane does not serve Claude Code requests {_NOT_ANTHROPIC}"),
    # body_refusal: Fable while the lane's fable toggle is off.
    "credit_lane_fable_off": CreditLaneCode(
        "lane_incapable", "Fable disabled", "relay",
        f"credit lane has Fable switched off {_NOT_ANTHROPIC}"),
    # ── The provider credit relays (claude-pool ``openai_credit_relay.py`` /
    # ``gemini_credit_relay.py``, faces openai-elr / gemini-elr) answer
    # ``{"error": {"code": c, "type": c, "message": c}}`` with their own codes.
    # 2026-12-19/20: a dry openai-elr answered 503 credit_lane_unavailable 124
    # times and every one rendered "unclassified error", armed no credit
    # cooldown, and was retried on the next turn.
    # No key the relay may spend from: each is out of credit, has no fresh
    # balance read, or is held in reserve. The body carries no per-key reason.
    "credit_lane_unavailable": CreditLaneCode(
        "quota_model", "no credit key", "relay",
        "no usable credit key at the relay (out of credit, balance unread or reserved)"),
    # The vendor said the prepaid balance is gone (gemini 402).
    "credit_exhausted": CreditLaneCode(
        "quota_model", "credit used up", "relay",
        "prepaid credit used up on the relay's key"),
    # The balance file is older than the relay's limit, so it will not spend.
    "credit_unknown_credit_state": CreditLaneCode(
        "pool_pressure", "credit balance unread", "relay",
        f"relay has no fresh balance read for its key and will not spend {_NOT_VENDOR}"),
    # Card guard: only a key seen as prepay with auto-reload off may serve.
    "credit_billing_posture_unsafe": CreditLaneCode(
        "pool_pressure", "billing guard tripped", "relay",
        f"key is not prepay with auto-reload off, relay will not spend {_NOT_VENDOR}"),
    "credit_quarantined": CreditLaneCode(
        "pool_pressure", "credit key quarantined", "relay",
        f"relay quarantined its credit key {_NOT_VENDOR}"),
    # The account row is switched off (the lane switch is credit_lane_off).
    "credit_off": CreditLaneCode(
        "pool_pressure", "credit key off", "relay",
        "credit key disabled at the relay"),
    "credit_credential_unavailable": CreditLaneCode(
        "pool_pressure", "credit key unreadable", "relay",
        f"relay could not read its credit key {_NOT_VENDOR}"),
    "credit_config_invalid": CreditLaneCode(
        "pool_pressure", "credit config invalid", "relay",
        f"credit lane config unreadable at the relay {_NOT_VENDOR}"),
    "credit_rate_limited": CreditLaneCode(
        "rate_upstream", "credit rate limited", "relay",
        "vendor rate limited every usable credit key"),
    "credit_caller_unauthorized": CreditLaneCode(
        "auth", "relay auth failed", "client→relay",
        f"credit relay refused our caller key {_NOT_VENDOR}"),
    "credit_route_invalid": CreditLaneCode(
        "lane_incapable", "route not served", "relay",
        f"credit relay does not serve this path {_NOT_VENDOR}"),
    "credit_payload_invalid": CreditLaneCode(
        "lane_incapable", "credits refused request", "relay",
        f"credit relay could not read the request {_NOT_VENDOR}"),
    "credit_model_denied": CreditLaneCode(
        "lane_incapable", "model not allowed", "relay",
        f"model is not on the credit lane's list {_NOT_VENDOR}"),
    # Sent to the vendor, then the answer was unusable. Never re-sent on
    # another key: the request may be billed.
    "credit_stream_invalid": CreditLaneCode(
        "conn", "bad vendor stream", "relay",
        "vendor's stream was malformed at the relay, not re-sent"),
    "credit_upstream_interrupted": CreditLaneCode(
        "conn", "vendor link dropped", "relay",
        "relay lost the vendor connection before an answer, not re-sent"),
}
_CREDIT_SEAT_RE = re.compile(r"\b(?:on|for) (local|sub-vps-\d+)\b")
_CREDIT_EXC_RE = re.compile(r"\(([A-Z]\w*(?:Error|Exception|Timeout))\)")
_CREDIT_WHY_RE = re.compile(r"no eligible credit key \(([a-z_]+)\)")
_CREDIT_LIMIT_RE = re.compile(r"\bof a (\d+(?:\.\d+)?) s limit\b")
_CREDIT_ELAPSED_RE = re.compile(r"\bafter (\d+(?:\.\d+)?) s\b")
_CREDIT_MB_RE = re.compile(r"\bwith (\d+(?:\.\d+)?) MB to send\b")


def _credit_error_obj(body: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(body, dict):
        return None
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def credit_lane_code(body: Any, text: Optional[str] = None) -> Optional[str]:
    """The credit-lane relay code of an error (a key of
    :data:`CREDIT_LANE_ERROR_CODES`), else None. Reads only ``error.type`` of
    the Anthropic-shaped body (or the inner object the SDK passes): a
    ``credit_*`` string elsewhere in the text is not the relay's answer.
    ``text`` is unused; kept so callers pass the same pair as the other readers."""
    cand = str((_credit_error_obj(body) or {}).get("type") or "").strip().lower()
    return cand if cand in CREDIT_LANE_ERROR_CODES else None


def _credit_message(body: Any, text: Optional[str]) -> str:
    obj = _credit_error_obj(body)
    msg = (obj or {}).get("message")
    return str(msg) if isinstance(msg, str) else str(text or "")


def credit_lane_seat(body: Any, text: Optional[str] = None) -> Optional[str]:
    """The seat (credit key persona) a credit-lane message names
    (``... on sub-vps-12 ...`` / ``... for local``), else None."""
    m = _CREDIT_SEAT_RE.search(_credit_message(body, text))
    return m.group(1) if m else None


def credit_lane_exc(body: Any, text: Optional[str] = None) -> Optional[str]:
    """The exception class a credit-lane message names (``(TimeoutError)``), else None."""
    m = _CREDIT_EXC_RE.search(_credit_message(body, text))
    return m.group(1) if m else None


def credit_lane_why(body: Any, text: Optional[str] = None) -> Optional[str]:
    """Why ``credit_lane_exhausted`` found no key (``exhausted``, ``egress_down``, ...)."""
    m = _CREDIT_WHY_RE.search(_credit_message(body, text))
    return m.group(1) if m else None


def credit_lane_upload(body: Any, text: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """``(limit_s, mb)`` an upload-failed message names (``of a 120 s limit``,
    ``with 1.7 MB to send``); each None when absent."""
    msg = _credit_message(body, text)
    lim, mb = _CREDIT_LIMIT_RE.search(msg), _CREDIT_MB_RE.search(msg)
    return (lim.group(1) if lim else None), (mb.group(1) if mb else None)


_CREDIT_TIMEOUT_HEADS = {"credit_upstream_read_failed": "seat timed out",
                         "credit_upstream_write_failed": "upload timed out"}


def credit_lane_head(code: str, exc: Optional[str] = None) -> Optional[str]:
    """The head label of a credit-lane code: ``seat timed out`` / ``upload
    timed out`` when the read / upload failed on a timeout, else the table's
    own label."""
    entry = CREDIT_LANE_ERROR_CODES.get(str(code or ""))
    if entry is None:
        return None
    if code in _CREDIT_TIMEOUT_HEADS and exc and (
            exc == "TimeoutError" or exc.endswith("Timeout")):
        return _CREDIT_TIMEOUT_HEADS[code]
    return entry.head


class DuetCode(NamedTuple):
    """How a fallback row names one claude-duet provider code (t_64f7789f).

    ``error_type``: the ``error.type`` the provider writes the code under (the
    row applies only to that pair: a lane name passed through under another
    type takes that type's generic row). ``trigger_class``: the §4.1 class
    :func:`classify_trigger` returns. ``head``: the announce head label (2-3
    words). ``hop``: the leg that failed (``fallback_policy.HOPS``). ``cause``:
    the rider; ``{name}`` is the code itself (a pass-through lane name)."""

    error_type: str
    trigger_class: str
    head: str
    hop: str
    cause: str


# claude-pool ``duet_provider.py`` (provider ``claude-duet``, :18824) answers
# ``{"error": {"message", "type", "code"}}`` through ``err(code, type, msg)``.
# Before this table both live fallbacks (2026-12-20 04:44 stream, 04:57 tools)
# rendered "unclassified error (relay sent no headers)".
# tests/agent/test_fallback_duet_codes.py pins it against the provider's list.
# Families: duet_refused = nothing was sent; duet_error / duet_timeout = the
# task may have been sent, the provider will not send it again; the request
# shape 400s fail the same way every turn until the caller changes.
_DUET_REFUSED, _DUET_ERROR, _DUET_TIMEOUT = "duet_refused", "duet_error", "duet_timeout"
_DUET_BAD_REQUEST, _DUET_AUTH, _DUET_SERVER = (
    "invalid_request_error", "authentication_error", "server_error")
_DUET_SENT = "the task may have been sent, not sent again"
DUET_ERROR_CODES: Dict[str, DuetCode] = {
    # 503 duet_refused: refused before any send.
    "KILL_SWITCH": DuetCode(
        _DUET_REFUSED, "pool_pressure", "Duet switched off", "relay",
        f"claude-duet switched off at our provider {_NOT_ANTHROPIC}, nothing sent"),
    "NO_SLOT": DuetCode(
        _DUET_REFUSED, "pool_pressure", "Duet slots full", "relay",
        f"every claude-duet turn slot busy at our provider {_NOT_ANTHROPIC}, nothing sent"),
    "LEDGER_UNREADABLE": DuetCode(
        _DUET_REFUSED, "pool_pressure", "Duet ledger unreadable", "relay",
        f"our provider's Duet send ledger is unreadable {_NOT_ANTHROPIC}, nothing sent"),
    # 502 / 409 duet_error: a send may have landed.
    "SEND_UNKNOWN": DuetCode(
        _DUET_ERROR, "conn", "Duet send unknown", "relay→bridge",
        f"an earlier copy of this Duet task hit a lane error, {_DUET_SENT}"),
    "IN_FLIGHT": DuetCode(
        _DUET_ERROR, "conn", "Duet turn busy", "relay",
        "another request of ours is sending this Duet task now, not sent again"),
    "FILE_UNAVAILABLE": DuetCode(
        _DUET_ERROR, "conn", "Duet file unreadable", "relay→bridge",
        "Duet finished but our provider could not read its attached file, not sent again"),
    # 504 duet_timeout: the task keeps running on Duet.
    "TIMEOUT": DuetCode(
        _DUET_TIMEOUT, "conn", "Duet timed out", "relay→bridge",
        "Duet did not finish within our provider's wait, the task keeps running, "
        "not sent again"),
    # 400 / 404 / 415 invalid_request_error: the request shape; nothing sent.
    "stream_unsupported": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "Duet cannot stream", "relay",
        f"claude-duet cannot serve this request's stream mode {_NOT_ANTHROPIC}"),
    "tools_unsupported": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "Duet refuses tools", "relay",
        f"claude-duet cannot run the caller's tools, Duet runs its own agent loop "
        f"{_NOT_ANTHROPIC}"),
    "vision_unsupported": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "Duet takes text", "relay",
        f"claude-duet takes text only, not images {_NOT_ANTHROPIC}"),
    "model_not_found": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "model not served", "relay",
        f"model is not on claude-duet's list {_NOT_ANTHROPIC}"),
    "not_found": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "route not served", "relay",
        f"claude-duet does not serve this path {_NOT_ANTHROPIC}"),
    "invalid_request_error": DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "Duet refused request", "relay",
        f"claude-duet could not take the request as sent {_NOT_ANTHROPIC}"),
    # Too big for one Duet message: compact and retry, as for any 413.
    "context_length_exceeded": DuetCode(
        _DUET_BAD_REQUEST, PAYLOAD_TOO_LARGE_CLASS, "turn too large", "relay",
        f"turn too large for one Duet message {_NOT_ANTHROPIC}, nothing sent"),
    "host_not_allowed": DuetCode(
        _DUET_BAD_REQUEST, "auth", "Duet host refused", "client→relay",
        f"our claude-duet provider refused the request's Host {_NOT_ANTHROPIC}, nothing sent"),
    "unauthorized": DuetCode(
        _DUET_AUTH, "auth", "Duet auth failed", "client→relay",
        f"our claude-duet provider refused the harness's key {_NOT_ANTHROPIC}, nothing sent"),
    "INTERNAL": DuetCode(
        _DUET_SERVER, "conn", "Duet provider failed", "relay",
        f"our claude-duet provider failed mid-turn {_NOT_ANTHROPIC}, {_DUET_SENT}"),
}
# An unlisted code (the duet lane's own refusal / error names, passed through
# as the code) is named from its ``error.type``: a head and the name itself,
# never "unclassified".
DUET_TYPE_ROWS: Dict[str, DuetCode] = {
    _DUET_REFUSED: DuetCode(
        _DUET_REFUSED, "pool_pressure", "Duet send refused", "relay→bridge",
        f"duet lane refused the send ({{name}}) {_NOT_ANTHROPIC}, nothing sent"),
    _DUET_ERROR: DuetCode(
        _DUET_ERROR, "conn", "Duet send failed", "relay→bridge",
        f"duet lane error {{name}}, {_DUET_SENT}"),
    _DUET_TIMEOUT: DUET_ERROR_CODES["TIMEOUT"],
    _DUET_BAD_REQUEST: DuetCode(
        _DUET_BAD_REQUEST, "lane_incapable", "Duet refused request", "relay",
        f"claude-duet refused the request ({{name}}) {_NOT_ANTHROPIC}"),
    _DUET_AUTH: DUET_ERROR_CODES["unauthorized"],
    _DUET_SERVER: DUET_ERROR_CODES["INTERNAL"],
}
# Types only the Duet provider writes: recognised whatever the provider label.
_DUET_OWN_TYPES = frozenset((_DUET_REFUSED, _DUET_ERROR, _DUET_TIMEOUT))


def duet_error(body: Any, provider: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """``(code, error.type)`` of a claude-duet provider error body, else None.

    A ``duet_*`` type is the provider's own answer on any route; the generic
    types (``invalid_request_error`` and the rest) count only when the failing
    provider is ``claude-duet``: another lane's ``model_not_found`` is not ours.
    An empty code falls back to the type."""
    obj = _credit_error_obj(body)
    if not isinstance(obj, dict):
        return None
    typ = str(obj.get("type") or "").strip()
    if typ not in DUET_TYPE_ROWS:
        return None
    if typ not in _DUET_OWN_TYPES:
        from agent.duet_receipt import is_duet_provider

        if not is_duet_provider(provider):
            return None
    code = str(obj.get("code") or "").strip() or typ
    return code, typ


def duet_code_entry(code: Any, error_type: Any) -> Optional[DuetCode]:
    """The table row of ``code`` written under ``error_type``; else the type's
    generic row; None when the type is not one the provider writes."""
    entry = DUET_ERROR_CODES.get(str(code or ""))
    if entry is not None and entry.error_type == error_type:
        return entry
    return DUET_TYPE_ROWS.get(str(error_type or ""))


def in_stream_error_body(body: Any) -> bool:
    """True for an Anthropic-shaped error event (``{"type": "error", "error":
    {...}}``): the error JSON a relay sends in-stream after it answered 200."""
    return (isinstance(body, dict) and body.get("type") == "error"
            and isinstance(body.get("error"), dict))


def anthropic_credit_refusal(body: Any) -> bool:
    """True when ``body`` is Anthropic's own error (its ``req_`` request id)
    whose message says the key's credits ran out ("Your credit balance is too
    low", t_2ff17f3d). Never a relay's own answer: those carry no request id."""
    if not in_stream_error_body(body) or not str(body.get("request_id") or "").startswith("req_"):
        return False
    from agent.fallback_policy import _CREDIT_NEEDLES

    msg = str(body["error"].get("message") or "").lower()
    return any(n in msg for n in _CREDIT_NEEDLES)


_CONN_EXC_NAMES = frozenset((
    "APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout",
    "ReadError", "ReadTimeout", "RemoteProtocolError", "IncompleteRead",
    "ConnectionError", "ConnectionResetError", "TimeoutError",
))


def _norm(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"[0-9a-f]{8,}", "H", t)
    t = re.sub(r"\d+", "N", t)
    return re.sub(r"\s+", " ", t).strip()


def err_hash(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    return hashlib.sha1(_norm(text).encode("utf-8", "replace")).hexdigest()[:10]


def _lower_headers(headers: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        items = headers.items() if headers is not None else ()
        for k, v in items:
            out[str(k).lower()] = str(v)
    except Exception:  # noqa: BLE001
        pass
    return out


_CPA_NO_AUTH = ("auth_unavailable", "no auth available")
_CPA_LAST_UPSTREAM = "last upstream error:"
# cpa sends the same "no auth available" when its credentials EXIST but are all
# cooling down / overloaded, appending the last upstream error (t_03fb601f:
# codex "server_is_overloaded" rendered "OAuth revoked (401)"). Ordered.
_CPA_CAPACITY_UPSTREAM: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("pool_pressure", ("overloaded",)),
    # Not a bare "rate": it is inside "generate"/"accurate".
    ("rate_upstream", ("429", "rate limit", "rate_limit", "ratelimit", "too many requests")),
    ("quota_seat", ("quota",)),
)
_CPA_COOLDOWN = ("cooldown", "credential_quota")


def cpa_auth_unavailable_class(text: Optional[str]) -> Optional[str]:
    """Trigger class of a CLIProxyAPI ``auth_unavailable`` body, else None.

    Bare (no credential loaded) is ``auth``. With a capacity-flavoured
    ``last upstream error:`` or a cooldown reason it is the matching capacity
    class. Shared by ``classify_text`` and ``agent.error_classifier`` so the
    ledger class and the runtime verdict cannot drift."""
    t = (text or "").lower()
    if not any(n in t for n in _CPA_NO_AUTH):
        return None
    _, sep, upstream = t.partition(_CPA_LAST_UPSTREAM)
    if sep:
        for cls, needles in _CPA_CAPACITY_UPSTREAM:
            if any(n in upstream for n in needles):
                return cls
    if any(n in t for n in _CPA_COOLDOWN):
        return "quota_seat"
    return "auth"


def _model_cap(t: str) -> bool:
    """The Claude CLI cap sentence ("You've reached your Fable limit", "... Opus 4.5
    limit"): error_classifier's regex, so the two never disagree."""
    from agent.error_classifier import _CLAUDE_CLI_USAGE_CAP_RE

    return bool(_CLAUDE_CLI_USAGE_CAP_RE.search(t))


def classify_text(text: Optional[str], *, http_status: Optional[int] = None,
                  exc_name: Optional[str] = None,
                  reason: Optional[str] = None) -> str:
    """§4.1 text table. Total: always returns a member of TRIGGER_CLASSES."""
    if reason == "content_policy_blocked":
        return "refusal"
    cpa = cpa_auth_unavailable_class(text)
    if cpa is not None:
        return cpa
    t = (text or "").lower()
    # The relay's pinned-sub refusal names its own reason; a quota reason is
    # that quota class, as the relay states it under v2 (claude-pool
    # t_f03e39fc). A lane without v2 headers rendered "unclassified error"
    # under a "provider overloaded" label (t_b163e2e6). Only a refusal at the
    # START of the current message counts (pin_refusal_reason, t_d41de21a).
    from agent.error_classifier import pin_refusal_reason

    pin_why = pin_refusal_reason(text) if text else None
    if pin_why in ("quota_seat", "quota_model"):
        return pin_why
    for cls, needles in _TEXT_TABLE:
        if any(n in t for n in needles) or (cls == "quota_seat" and _model_cap(t)):
            return cls
    if exc_name in _CONN_EXC_NAMES:
        return "conn"
    # Last resort, same as the runtime classifier (error_classifier routes an
    # otherwise-unrecognized 403 to FailoverReason.auth) (C7 k80).
    if http_status in (401, 403):
        return "auth"
    return "unclassified"


def prompt_too_large_code(body: Any) -> Optional[str]:
    """``prompt_too_large`` when the error body carries it as its ``code`` (top
    level, or inside ``error``: the gemini bridge's 413 is
    ``{"error": {"type": "invalid_request_error", "code": "prompt_too_large"}}``
    and the OpenAI SDK passes the inner object), else None. Never raises."""
    if not isinstance(body, dict):
        return None
    for obj in (body, body.get("error")):
        if isinstance(obj, dict):
            for key in ("code", "error_code"):
                c = str(obj.get(key) or "").strip().lower()
                if c in _PAYLOAD_TOO_LARGE_CODES:
                    return c
    return None


def classify_trigger(*, text: Optional[str] = None,
                     http_status: Optional[int] = None,
                     headers: Any = None,
                     body: Any = None,
                     exc_name: Optional[str] = None,
                     reason: Optional[str] = None,
                     floor: Any = None,
                     provider: Optional[str] = None) -> Tuple[str, str]:
    """Return ``(trigger_class, class_source)``.

    ``provider`` is the failing lane: it lets a claude-duet body's generic
    ``error.type`` (``invalid_request_error``, ...) name its class from
    :data:`DUET_ERROR_CODES`.

    class_source is ``relay_header`` | ``relay_stream`` | ``text`` |
    ``floor``. ``floor`` is the evidence of a billed response the loop
    rejected (:func:`stash_response_failure`): with no http/exc/text class it
    names the failure ``provider_invalid_response`` instead of ``unclassified``.
    A wall-budget cut (``exc_name`` ``FallbackWallBudgetExceeded``) is
    ``no_first_byte_budget`` / ``harness``: the harness, not the relay, ended it.
    """
    if exc_name == _BUDGET_CUT_EXC:
        return NO_FIRST_BYTE_BUDGET_CLASS, "harness"
    if exc_name == _RELAY_EXHAUSTED_EXC:
        return "quota_model", "relay_probe"
    h = _lower_headers(headers)
    rc = (h.get("x-relay-error-class") or "").strip().lower()
    if rc:
        if rc in _RELAY_CLASSES:
            return rc, "relay_header"
        if rc != "upstream_passthrough":
            return "unclassified", "relay_header"
    else:
        stream_rc = None
        if isinstance(body, dict):
            stream_rc = body.get("relay_error_class")
            if stream_rc is None and isinstance(body.get("error"), dict):
                stream_rc = body["error"].get("relay_error_class")
        if isinstance(stream_rc, str) and stream_rc.strip():
            s = stream_rc.strip().lower()
            if s in _RELAY_CLASSES:
                return s, "relay_stream"
            if s != "upstream_passthrough":
                return "unclassified", "relay_stream"
    # The claude-duet provider's own code (DUET_ERROR_CODES, t_64f7789f). Ahead of
    # the bridge table: its context_length_exceeded is not the bridge's.
    duet = duet_error(body, provider)
    if duet:
        return duet_code_entry(*duet).trigger_class, "relay_code"
    # Too large for the route: the error classifier's verdict (any 413 that is not a
    # request-BODY byte cap) or the bridge's ``prompt_too_large`` code. Compact and
    # retry on the same provider, never a provider fault (t_fdacd530).
    if prompt_too_large_code(body):
        return PAYLOAD_TOO_LARGE_CLASS, "relay_code"
    if reason == PAYLOAD_TOO_LARGE_CLASS:
        return PAYLOAD_TOO_LARGE_CLASS, "classifier"
    # A bridge machine code in the body is the lane refusing the request shape:
    # it beats the text table, whose rows describe upstream/relay capacity
    # (t_1ed37625: "tools[] must be empty (52 tools)" rendered "unclassified").
    from agent.fallback_capability import (body_lane_incapable_code, bridge_code_entry,
                                           bridge_error_code)

    if body_lane_incapable_code(body, text) or reason == LANE_INCAPABLE_CLASS:
        return LANE_INCAPABLE_CLASS, "relay_code"
    # Any other bridge / DPX content-alias machine code names its class from ONE
    # table (fallback_capability.BRIDGE_ERROR_CODES / CONTENTALIAS_ERROR_CODES): a
    # 409 tui_busy rendered "unclassified error (Anthropic 409)" (t_5d79bfea).
    entry = bridge_code_entry(bridge_error_code(body, text))
    if entry:
        return entry.trigger_class, "relay_code"
    # The credit-lane relay's own code (claude-elr) names its class from
    # CREDIT_LANE_ERROR_CODES: a dry lane's 503 credit_lane_exhausted classed
    # "unclassified", so no sticky episode armed and every turn paid two 503s on
    # the dry lane before falling back (t_0acbfa66).
    ccode = credit_lane_code(body, text)
    if ccode:
        return CREDIT_LANE_ERROR_CODES[ccode].trigger_class, "relay_code"
    if body and http_status in (None, 503):
        # The pinned-sub quota refusal from the structured body, anchored at the
        # start of the current message (pin_refusal_reason, t_d41de21a).
        from agent.error_classifier import pin_refusal_reason

        pin_why = pin_refusal_reason(body)
        if pin_why in ("quota_seat", "quota_model"):
            return pin_why, "text"
    cls = classify_text(text, http_status=http_status, exc_name=exc_name,
                        reason=reason)
    if (cls == "unclassified" and isinstance(floor, dict)
            and floor.get("site") == REFUSAL_FLOOR_SITE):
        # A billed HTTP-200 refusal (stop_reason=refusal / content_filter).
        return "refusal", "floor"
    if (cls == "unclassified" and isinstance(floor, dict) and floor.get("site")
            and not text and http_status is None and not exc_name):
        return INVALID_RESPONSE_CLASS, "floor"
    return cls, "text"


def floor_err_hash(floor: Any) -> Optional[str]:
    """err_hash of a rejected-response floor: hash(site, stop_reason,
    content_blocks), so a repeat of the same empty shape is recognisable
    (t_d35beb85). None without a floor site."""
    if not isinstance(floor, dict) or not floor.get("site"):
        return None
    key = f"{floor.get('site')}|{floor.get('stop_reason')}|{floor.get('content_blocks')}"
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:10]


def pending_err_hash(pending: Any) -> Optional[str]:
    """err_hash of a stashed failing call: the text hash, else the floor hash.
    A refusal floor is evidence for the rider only: its repeat policy stays the
    refusal cooldown, so it yields no hash here (t_5d79bfea)."""
    if not isinstance(pending, dict):
        return None
    if pending.get("text"):
        return err_hash(pending.get("text"))
    if (pending.get("floor") or {}).get("site") == REFUSAL_FLOOR_SITE:
        return None
    return floor_err_hash(pending.get("floor"))


def empty_tool_use_floor(response: Any) -> bool:
    """The retry-in-place shape (t_d35beb85): a parsed (HTTP 200) response
    whose ``stop_reason`` is ``tool_use`` and whose ``content`` list is EMPTY.
    Measured 17x in 24 h on claude-alr across 6 seats: a transient empty body
    from the same model, so one same-route retry (warm cache) beats a
    cross-provider failover (cold cache). Never raises."""
    try:
        if response is None:
            return False
        content = getattr(response, "content", None)
        return (getattr(response, "stop_reason", None) == "tool_use"
                and isinstance(content, list) and len(content) == 0) or thinking_only_tool_use(response)
    except Exception:  # noqa: BLE001
        return False


_THINKING_BLOCK_TYPES = frozenset(("thinking", "redacted_thinking"))


def thinking_only_tool_use(response: Any) -> bool:
    """``stop_reason=tool_use`` whose content is ONLY thinking blocks (t_a31296b2, shape S11):
    the empty tool_use body above with a thinking block in front, 10x in the wild 10-08..10.
    The stop names a tool call that never arrived, so it is a provider invalid response, not a
    model that thought too long. Never raises."""
    try:
        content = getattr(response, "content", None)
        if getattr(response, "stop_reason", None) != "tool_use" or not isinstance(content, list) or not content:
            return False
        return all((b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) in _THINKING_BLOCK_TYPES
                   for b in content)
    except Exception:  # noqa: BLE001
        return False


def relay_gave_up_empty(response: Any) -> bool:
    """True when the pooled relay already retried this empty-content 200 and
    gave up (``x-pool-empty-content-retried: gave_up``, claude-pool #193): it
    re-sent the request on the same seat once, then on one OTHER seat, and
    both came back empty. A harness same-route retry would re-enter the same
    relay ladder (2 more billed calls on the same affinity seat); fail over
    instead (t_9d411670: 0/13 different-seat or cross-provider retries
    repeated the empty, vs 12/22 same-seat retries). Never raises."""
    try:
        ph = _lower_headers(getattr(response, "pool_headers", None))
        return (ph.get("x-pool-empty-content-retried") or "").strip().lower() == "gave_up"
    except Exception:  # noqa: BLE001
        return False


def relay_error_class(error: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(class, source)`` the relay stated on ``error``, else ``(None, None)``.

    Reads the ``x-relay-error-class`` response header first (pre-stream, and
    also present on a buffered stream error), then ``relay_error_class`` in the
    error body: top level (Anthropic SDK: the whole SSE event) or inside
    ``error`` (OpenAI SDK raises with ``body=data["error"]``, the inner object).
    Unknown values come back verbatim; callers map them. Never raises.
    """
    try:
        response = getattr(error, "response", None)
        h = _lower_headers(getattr(response, "headers", None))
        rc = (h.get("x-relay-error-class") or "").strip().lower()
        if rc:
            return rc, "relay_header"
        body = getattr(error, "body", None)
        if isinstance(body, dict):
            s = body.get("relay_error_class")
            if s is None and isinstance(body.get("error"), dict):
                s = body["error"].get("relay_error_class")
            if isinstance(s, str) and s.strip():
                return s.strip().lower(), "relay_stream"
    except Exception:  # noqa: BLE001
        pass
    return None, None


def pending_trigger(agent: Any) -> Optional[Tuple[str, str]]:
    """Peek (do NOT consume) ``(trigger_class, class_source)`` of the stashed
    failing call. None when nothing fresh is stashed. Never raises."""
    try:
        pending = getattr(agent, "_pending_fallback_error", None)
        if not isinstance(pending, dict):
            return None
        if time.monotonic() - float(pending.get("at") or 0) > _PENDING_MAX_AGE_S:
            return None
        return classify_trigger(
            text=pending.get("text"), http_status=pending.get("status"),
            headers=pending.get("headers"), body=pending.get("body"),
            exc_name=pending.get("exc"), floor=pending.get("floor"),
            provider=pending.get("provider"))
    except Exception:  # noqa: BLE001
        return None


def pending_trigger_class(agent: Any) -> Optional[str]:
    """Peek (do NOT consume) the §4.1 class of the stashed failing call, so
    the failover arm/gate can branch on class before the ledger row consumes
    the slot. None when nothing fresh is stashed. Never raises."""
    trig = pending_trigger(agent)
    return trig[0] if trig else None


#: Why a fork child's unserved first call ended, when the lane answered HTTP 402 (t_60632505). A reason, not a
#: trigger class: no route changes, so no cooldown or sticky rule reads it.
OUT_OF_CREDITS = "out_of_credits"


def pending_out_of_credits(agent: Any, reason: Any) -> bool:
    """True when the stashed failing call is a billing HTTP 402. A spent usage window is a plan limit, not
    credits (the same split as ``fallback_policy._confirmed_reason_cause``). Peeked, not consumed."""
    pending = getattr(agent, "_pending_fallback_error", None)
    if not isinstance(pending, dict) or pending.get("status") != 402 or _reason_value(reason) != "billing":
        return False
    from agent.error_classifier import _NOUS_USAGE_WINDOW_402_CODE, _extract_error_code

    return _extract_error_code(pending.get("body") or {}) != _NOUS_USAGE_WINDOW_402_CODE


def quota_seat_on_relay(agent: Any) -> bool:
    """True when the failing call is a seat-level quota (``quota_seat``) on a
    pool relay provider. Such a limit is the relay's to rotate around: the
    harness neither benches the model (``_rate_limited_until``) nor runs
    ``apply_quota_gate`` for it (spec §4.1 / Phase 1b). Direct pins
    (claude-bpx-N / claude-apx-N) are excluded: there the seat IS the provider."""
    from agent.fallback_policy import pool_can

    return (pool_can(getattr(agent, "provider", None), "seat_attribution")
            and pending_trigger_class(agent) == "quota_seat")


def pending_floor_repeat(agent: Any) -> bool:
    """True when the stashed failing call is a same-shape repeat of a
    rejected response after a same-route retry (t_d35beb85). The failover then
    skips entries on the failing provider: a provider-wide fault is never
    answered with a model swap on that provider (2026-09-30). Peeked, not
    consumed. Never raises."""
    try:
        pending = getattr(agent, "_pending_fallback_error", None)
        if not isinstance(pending, dict):
            return False
        if time.monotonic() - float(pending.get("at") or 0) > _PENDING_MAX_AGE_S:
            return False
        return bool((pending.get("floor") or {}).get("repeat"))
    except Exception:  # noqa: BLE001
        return False


def _scrub(text: str) -> str:
    try:
        from agent.redact import redact_sensitive_text

        # Persisted error preview: a non-navigation sink, so URL query credentials
        # and user:pass@ userinfo are redacted too (Backfill C3).
        return redact_sensitive_text(text, force=True, redact_url_credentials=True)
    except Exception:  # noqa: BLE001
        return ""


# Dead-letter ledger for unclassified fallback riders (t_a716610d).
DEAD_LETTER_BODY_MAX = 400
DEAD_LETTER_REL = ("state", "fallback-unclassified.jsonl")
# Memory bound on the kept raw body. Scrubbing runs on ALL of it before the
# 400-char cut, so only a secret starting in the first 400 chars and ending
# past 64 KiB could be split; an unterminated key block is cut anyway
# (:func:`_cut_unterminated_key`). Error bodies are small; 64 KiB covers an
# HTML error page head.
_DL_RAW_MAX = 65536
_DL_HEADER_PREFIXES = ("x-relay-", "retry-after", "anthropic-ratelimit-")
_KEY_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE)


def _dead_letter_headers(headers: Any) -> Dict[str, str]:
    return {k: v for k, v in _lower_headers(headers).items()
            if k.startswith(_DL_HEADER_PREFIXES)}


def _raw_body_text(response: Any, body: Any, msg: str) -> Any:
    """The failing response body: parsed JSON (dict/list) when there is any,
    so the scrubber sees decoded strings (``https:\\/\\/u:p@h`` on the wire
    hides URL credentials from it), else the wire text, else the message.
    Never raises."""
    text = None
    try:
        text = getattr(response, "text", None) if response is not None else None
    except Exception:  # noqa: BLE001 - an unread stream raises here
        text = None
    if isinstance(text, str) and text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, (dict, list)):
                return parsed
            if isinstance(parsed, str):  # a top-level JSON string: decoded too
                return parsed[:_DL_RAW_MAX]
        except Exception:  # noqa: BLE001
            pass
    if isinstance(body, (dict, list)):
        return body
    if isinstance(text, str) and text:
        return text[:_DL_RAW_MAX]
    if isinstance(body, str) and body:
        return body[:_DL_RAW_MAX]
    return str(msg or "")[:_DL_RAW_MAX]


def _cut_unterminated_key(text: str) -> str:
    """Fail closed on a key block the redactor could not match whole."""
    m = _KEY_BEGIN_RE.search(text)
    return text if m is None else text[:m.start()] + "[REDACTED PRIVATE KEY]"


def _scrub_dead_letter(text: str) -> str:
    """``_scrub`` plus the repo's leak-corpus catalog (LCM sensitive patterns,
    ``all``): the core redactor misses ``op://`` refs, cookies and
    ``password: x`` lines, and this sink keeps raw bodies. Scrub the WHOLE
    string, cut later. Fails CLOSED ("")."""
    try:
        from types import SimpleNamespace

        from plugins.context_engine.lcm.ingest_protection import redact_sensitive_text

        out = _scrub(text)
        if text and not out:
            return ""
        out = redact_sensitive_text(out, SimpleNamespace(
            sensitive_patterns_enabled=True, sensitive_patterns=["all"])) or ""
        return _cut_unterminated_key(out)
    except Exception:  # noqa: BLE001
        return ""


def _scrub_leaves(obj: Any, depth: int = 0) -> Any:
    """Scrub every decoded string (keys too) in a parsed JSON body."""
    if depth > 20:
        return "[depth]"
    if isinstance(obj, str):
        return _scrub_dead_letter(obj)
    if isinstance(obj, dict):
        return {_scrub_dead_letter(str(k)): _scrub_leaves(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub_leaves(v, depth + 1) for v in obj]
    return obj


def _dead_letter_body(raw: Any) -> str:
    """Scrubbed body, cut to DEAD_LETTER_BODY_MAX only after scrubbing."""
    if isinstance(raw, (dict, list)):
        # Per leaf, never redact_sensitive_text over json.dumps output (it can
        # eat JSON syntax; tests/agent/test_redact_json_leaf.py). _scrub_leaves
        # runs both scrubbers on every string; redact_sensitive_json adds the
        # key rule ("password": "..." masked whole). Fails CLOSED ("").
        try:
            from agent.redact import redact_sensitive_json

            leaves = redact_sensitive_json(
                _scrub_leaves(raw), force=True, redact_url_credentials=True)
            serialized = json.dumps(leaves, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            return ""
        return _cut_unterminated_key(serialized)[:DEAD_LETTER_BODY_MAX]
    return _scrub_dead_letter(str(raw or ""))[:DEAD_LETTER_BODY_MAX]


def dead_letter_path() -> Any:
    from pathlib import Path
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()).joinpath(*DEAD_LETTER_REL)


def note_unclassified(row: Optional[Dict[str, Any]], rendered: str,
                      floors: Any, *, path: Any = None) -> bool:
    """Append ONE JSON line to the dead-letter ledger for an announce rendered
    from a floor branch (``unclassified error`` / ``(hop unknown, sub
    unknown)`` / the generic ``connection issue`` head). The raw evidence
    (relay/retry/ratelimit headers, scrubbed 400-char body) is what the next
    ``_TEXT_TABLE`` row gets written from. Never raises; never touches the
    rendered text. Returns True when a line was written."""
    try:
        floors = [str(f) for f in (floors or ()) if f]
        if not floors:
            return False
        row = row if isinstance(row, dict) else {}
        ev = row.get("_dead_letter") if isinstance(row.get("_dead_letter"), dict) else {}
        rec = {
            "ts": time.time(),
            "session": row.get("session_id"),
            "provider": row.get("from_provider"),
            "model": row.get("from_model"),
            "to_provider": row.get("to_provider"),
            "to_model": row.get("to_model"),
            "http_status": row.get("http_status"),
            "exc_name": ev.get("exc"),
            "reason": row.get("reason"),
            "trigger_class": row.get("trigger_class"),
            "class_source": row.get("class_source"),
            "err_hash": row.get("err_hash"),
            "floors": floors,
            "headers": {str(k): _scrub_dead_letter(str(v))
                        for k, v in (ev.get("headers") or {}).items()},
            "body": _dead_letter_body(ev.get("body")),
            "rendered": _scrub_dead_letter(str(rendered or "")),
            # t_b2e9ef12 (additive): what the classifier had no name for.
            "socket_cause": ev.get("socket_cause"),
            "exc_chain": [str(n) for n in (ev.get("exc_chain") or ())],
            # host:port by construction (_endpoint); scrubbed anyway (defence in depth).
            "endpoint": (_scrub_dead_letter(str(ev["endpoint"])) or None)
            if ev.get("endpoint") else None,
            "elapsed_s": ev.get("elapsed_s"),
            "floor": {str(k): (_scrub_dead_letter(v) if isinstance(v, str) else v)
                      for k, v in (ev.get("floor") or {}).items()},
        }
        rec["cause"] = dead_letter_cause(rec)
        target = path or dead_letter_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception:  # noqa: BLE001
        logger.debug("fallback dead-letter write failed", exc_info=True)
        return False


# Socket-level cause of a no-status failure (t_b2e9ef12). The SDK raises a
# generic ``APIConnectionError``/``APITimeoutError``; the cause sits in the
# ``__cause__`` chain (httpx -> httpcore -> builtins). Checked in priority
# order over the WHOLE chain: a connect timeout's innermost link is a bare
# ``TimeoutError``, so innermost-wins would misname it a read timeout.
_SOCKET_CAUSES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("dns", ("gaierror", "herror")),
    ("connect_refused", ("ConnectionRefusedError",)),
    ("connect_timeout", ("ConnectTimeout",)),
    ("pool_timeout", ("PoolTimeout",)),
    ("tls", ("SSLError", "SSLCertVerificationError", "SSLZeroReturnError")),
    ("conn_reset", ("ConnectionResetError", "BrokenPipeError", "ConnectionAbortedError")),
    ("remote_protocol", ("RemoteProtocolError", "IncompleteRead", "RemoteDisconnected",
                         "LocalProtocolError")),
    ("read_timeout", ("ReadTimeout", "WriteTimeout", "APITimeoutError", "TimeoutError",
                      "timeout")),
    ("read_error", ("ReadError", "WriteError")),
    ("connect_error", ("ConnectError", "APIConnectionError", "ConnectionError")),
)
_EXC_CHAIN_MAX = 8


def exc_chain(exc: Any) -> list:
    """Class names along ``__cause__``/``__context__``, outermost first.
    Bounded and cycle-safe. Never raises."""
    out: list = []
    seen: set = set()
    try:
        while exc is not None and id(exc) not in seen and len(out) < _EXC_CHAIN_MAX:
            seen.add(id(exc))
            out.append(type(exc).__name__)
            exc = exc.__cause__ or exc.__context__
    except Exception:  # noqa: BLE001
        pass
    return out


def socket_cause(exc: Any) -> Optional[str]:
    """Named socket cause of ``exc`` (``connect_refused`` / ``read_timeout``
    / ``dns`` ...), or None when no link in its chain is a transport error
    (an HTTP status error). Never raises."""
    names = set(exc_chain(exc))
    for cause, members in _SOCKET_CAUSES:
        if names.intersection(members):
            return cause
    return None


def _attempt_seats(raw: Any) -> Optional[list]:
    """``x-pool-empty-content-attempts: sub-vps-18,sub-vps-18,sub-vps-23`` ->
    the seat list (at most 8 short tokens), else None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    seats = [t.strip() for t in raw.split(",") if t.strip()]
    seats = [t for t in seats if re.fullmatch(r"[A-Za-z0-9_.:-]{1,40}", t)][:8]
    return seats or None


def _perturbations(raw: Any) -> Optional[list]:
    """``x-pool-empty-content-perturbations: none,drop_fgts,drop_fgts+rotate``
    -> the ladder rung of each attempt (at most 8 short tokens), else None.
    Positional with the attempts header, so one malformed token rejects the
    whole list: dropping it would pin later rungs on the wrong attempt."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    rungs = [t.strip() for t in raw.split(",")]
    if not all(re.fullmatch(r"[A-Za-z0-9_+.-]{1,32}", t) for t in rungs):
        return None
    return rungs[:8]


# claude-pool #229 (claude_pool_relay.EC_REQUEST_ID_MISSING): the relay's slot
# for an attempt that got no upstream request id. Never a real id.
RELAY_REQUEST_ID_MISSING = "-"


def _request_ids(raw: Any) -> Optional[list]:
    """``x-pool-empty-content-request-ids: req_a,-,req_c`` -> the upstream
    request id of each billed empty attempt (at most 8), positional with the
    attempts header: a ``-`` placeholder, empty or malformed slot is None, so
    later ids stay on their attempt. None when no slot holds a real id."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    ids = [t.strip() for t in raw.split(",")][:8]
    ids = [t if t != RELAY_REQUEST_ID_MISSING
           and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", t) else None for t in ids]
    return ids if any(ids) else None


def _positional_ids(ids: Any) -> str:
    """Ledger/log form of a floor's ``relay_request_ids``: comma-joined, one
    slot per attempt, ``-`` where the attempt had no id (the relay's own
    placeholder). Readers joining to upstream ids skip ``-``."""
    return ",".join(str(x) if x else RELAY_REQUEST_ID_MISSING for x in ids)


def _prompt_tokens(usage: Any) -> Optional[int]:
    """Billed prompt size of one response: input + cache read + cache write
    (Anthropic usage fields), else None when none of them is an int."""
    if usage is None:
        return None
    parts = [getattr(usage, f, None) for f in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    parts = [p for p in parts if isinstance(p, int) and not isinstance(p, bool)]
    return sum(parts) if parts else None


def stash_response_failure(agent: Any, site: str, response: Any = None, *,
                           detail: Optional[str] = None,
                           elapsed_s: Optional[float] = None,
                           repeat: bool = False) -> None:
    """Evidence for a reason-less floor failover off a BILLED response the
    loop rejected (invalid shape, empty content). t_b2e9ef12: the 2026-10-01
    11:25 alr fallback was a relay 200 rejected here, and the dead-letter
    row was all nulls because nothing was stashed.

    It sets no ``text``/``status``/``headers``/``exc``; the ``floor`` alone
    names the class (``provider_invalid_response``), the err_hash
    (:func:`floor_err_hash`) and the seat (``served_by``) the rider renders
    (t_d35beb85). ``repeat`` marks a same-shape repeat after a same-route
    retry: the failover then skips entries on the failing provider.
    Never raises."""
    try:
        ph = _lower_headers(getattr(response, "pool_headers", None))
        usage = getattr(response, "usage", None)
        content = getattr(response, "content", None)
        floor = {
            "site": str(site),
            # Scrub the WHOLE detail before the cut: a cut that lands between a
            # URL password and its '@' would hide it from the redactor.
            "detail": (_scrub_dead_letter(str(detail))[:200] or None) if detail else None,
            "stop_reason": getattr(response, "stop_reason", None)
            if response is not None else None,
            "content_blocks": len(content) if isinstance(content, list) else None,
            "output_tokens": getattr(usage, "output_tokens", None)
            if usage is not None else None,
            "route_id": ph.get("x-pool-route-id"),
            "served_by": ph.get("x-pool-served-by"),
            "repeat": True if repeat else None,
            # t_6eddafcd: the relay's own empty-content ladder (claude-pool
            # #193): "gave_up" / "1" and, when sent, the seats it tried in order.
            "relay_retry": (ph.get("x-pool-empty-content-retried") or "").strip().lower() or None,
            "relay_attempts": _attempt_seats(ph.get("x-pool-empty-content-attempts")),
            "relay_perturbations": _perturbations(ph.get("x-pool-empty-content-perturbations")),
            # t_c706fd1e: each billed empty attempt's upstream request id
            # (claude-pool x-pool-empty-content-request-ids) and the prompt size.
            "relay_request_ids": _request_ids(ph.get("x-pool-empty-content-request-ids")),
            "prompt_tokens": _prompt_tokens(usage),
        }
        agent._pending_fallback_error = {
            "at": time.monotonic(),
            "status": None,
            "text": None,
            "headers": {},
            "body": None,
            "exc": None,
            "endpoint": None,
            "elapsed_s": _round_s(elapsed_s),
            "floor": {k: v for k, v in floor.items() if v is not None},
            "dl_headers": {},
            "dl_body": None,
        }
        if repeat:  # the same response was already logged by the first stash
            return
        logger.warning(
            "provider response rejected by the loop: site=%s stop_reason=%s "
            "content_blocks=%s output_tokens=%s route_id=%s served_by=%s elapsed_s=%s",
            floor["site"], floor["stop_reason"], floor["content_blocks"],
            floor["output_tokens"], floor["route_id"], floor["served_by"],
            _round_s(elapsed_s))
    except Exception:  # noqa: BLE001
        logger.debug("fallback ledger: response-failure stash failed", exc_info=True)


INVALID_RETRY_OUTCOMES = ("retry_ok", "retry_same", "retry_other", "retry_error", "fallback",
                          "relay_gave_up")
# Same-route retry backoff for the empty tool_use shape (card: <= 2 s; short
# enough to land inside the relay's affinity window so the cache is warm).
INVALID_RETRY_BACKOFF_S = 1.5


def record_invalid_response(agent: Any, floor: Any, outcome: str, *,
                            response: Any = None, path: Any = None) -> bool:
    """Append ONE structured ``invalid_response`` line per occurrence to
    ``$HERMES_HOME/state/model-route-changes.log`` (t_d35beb85), e.g.::

        2026-10-02T08:33:30 invalid_response class=provider_invalid_response
            provider=claude-alr model=claude-fable-5-1 served_by=sub-vps-2
            route_id=9ed7... stop_reason=tool_use content_blocks=0
            output_tokens=462 err_hash=... retry_outcome=retry_ok cache_read=231000

    (one line; ``key=value`` tokens, values never contain spaces). The
    ``failover|recovery`` parsers of this sink match on the second token and
    skip it. ``outcome`` is one of :data:`INVALID_RETRY_OUTCOMES`;
    ``cache_read`` is the retry's cache read when it came back valid (warm
    retry ≈ prompt). Never raises; returns True when a line was written."""
    try:
        import os

        fl = floor if isinstance(floor, dict) else {}
        fields = [
            ("class", INVALID_RESPONSE_CLASS),
            ("provider", getattr(agent, "provider", None)),
            ("model", getattr(agent, "model", None)),
            ("served_by", fl.get("served_by")),
            ("route_id", fl.get("route_id")),
            ("site", fl.get("site")),
            ("stop_reason", fl.get("stop_reason")),
            ("content_blocks", fl.get("content_blocks")),
            ("output_tokens", fl.get("output_tokens")),
            ("err_hash", floor_err_hash(fl)),
            ("session", getattr(agent, "session_id", None)),
            ("retry_outcome", outcome if outcome in INVALID_RETRY_OUTCOMES else "fallback"),
        ]
        usage = getattr(response, "usage", None) if response is not None else None
        cr = getattr(usage, "cache_read_input_tokens", None) if usage is not None else None
        if isinstance(cr, int):
            fields.append(("cache_read", cr))
        # t_3afed4f8: the relay's own ladder, so the row reconciles with the
        # rider built from the same floor (served_by is only the LAST seat).
        seats = [str(x) for x in (fl.get("relay_attempts") or ()) if x]
        if seats:
            fields += [("relay_attempts", len(seats)), ("relay_seats", ",".join(seats))]
        rungs = [str(x) for x in (fl.get("relay_perturbations") or ()) if x]
        if rungs:
            fields.append(("relay_ladder", ",".join(rungs)))
        if any(fl.get("relay_request_ids") or ()):
            fields.append(("relay_request_ids", _positional_ids(fl["relay_request_ids"])))

        def _tok(v: Any) -> str:
            return re.sub(r"\s+", "_", str(v)) if v not in (None, "") else "-"

        line = (time.strftime("%Y-%m-%dT%H:%M:%S") + " invalid_response "
                + " ".join(f"{k}={_tok(v)}" for k, v in fields))
        if path is None:
            home = os.environ.get("HERMES_HOME") or os.path.join(
                os.path.expanduser("~"), ".hermes")
            path = os.path.join(home, "state", "model-route-changes.log")
        os.makedirs(os.path.dirname(str(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        logger.warning("provider_invalid_response: %s", line.split(" ", 2)[2])
        return True
    except Exception:  # noqa: BLE001
        logger.debug("invalid_response count row failed", exc_info=True)
        return False


def _round_s(v: Any) -> Optional[float]:
    return round(float(v), 2) if isinstance(v, (int, float)) and v >= 0 else None


def stash_refusal(agent: Any, response: Any, *, stop_details: Any = None,
                  finish_reason: str = "content_filter") -> None:
    """Evidence for the failover off a billed HTTP-200 refusal (t_5d79bfea).

    ``handle_content_policy_refusal`` used to fail over with an empty pending
    slot, so the rider read ``content policy refusal (hop unknown, sub
    unknown)`` although the relay had answered 200 and named the seat in
    ``x-pool-served-by``. The floor (site ``content_filter``) carries that seat,
    the route id, ``stop_reason``, Anthropic's ``stop_details`` category and
    explanation, and the billed output tokens. Never raises."""
    try:
        ph = _lower_headers(getattr(response, "pool_headers", None))
        usage = getattr(response, "usage", None)
        out = None
        if usage is not None:
            out = getattr(usage, "output_tokens", None)
            if not isinstance(out, int):
                out = getattr(usage, "completion_tokens", None)
        sd = stop_details if isinstance(stop_details, dict) else {}
        expl = str(sd.get("explanation") or "").strip()
        if expl:
            expl = " ".join(_scrub_dead_letter(expl).split())
            if len(expl) > REFUSAL_EXPLANATION_MAX:
                expl = expl[:REFUSAL_EXPLANATION_MAX - 1].rstrip() + "…"
        floor = {
            "site": REFUSAL_FLOOR_SITE,
            "stop_reason": (getattr(response, "stop_reason", None) or finish_reason)
            if response is not None else finish_reason,
            "category": str(sd["category"]).strip() or None if sd.get("category") else None,
            "explanation": expl or None,
            "output_tokens": out if isinstance(out, int) else None,
            "route_id": ph.get("x-pool-route-id"),
            "served_by": served_by_seat(ph),
            "http_status": 200,
        }
        agent._pending_fallback_error = {
            "at": time.monotonic(),
            "status": None,
            "text": None,
            "headers": {},
            "body": None,
            "exc": None,
            "endpoint": None,
            "elapsed_s": None,
            "floor": {k: v for k, v in floor.items() if v is not None},
            "dl_headers": {},
            "dl_body": None,
        }
    except Exception:  # noqa: BLE001
        logger.debug("fallback ledger: refusal stash failed", exc_info=True)


def record_refusal(agent: Any, floor: Any, *, path: Any = None) -> bool:
    """One ``refusal`` line per HTTP-200 refusal in
    ``$HERMES_HOME/state/model-route-changes.log`` (t_5d79bfea), same
    ``key=value`` shape as :func:`record_invalid_response`::

        2026-10-07T21:52:26 refusal class=refusal provider=claude-alr
            model=claude-opus-5-5 served_by=sub-vps-11 route_id=1ed4...
            category=cyber stop_reason=refusal output_tokens=0 session=...

    Never raises; True when a line was written."""
    try:
        import os

        fl = floor if isinstance(floor, dict) else {}
        fields = [
            ("class", "refusal"),
            ("provider", getattr(agent, "provider", None)),
            ("model", getattr(agent, "model", None)),
            ("served_by", fl.get("served_by")),
            ("route_id", fl.get("route_id")),
            ("category", fl.get("category")),
            ("stop_reason", fl.get("stop_reason")),
            ("output_tokens", fl.get("output_tokens")),
            ("session", getattr(agent, "session_id", None)),
        ]

        def _tok(v: Any) -> str:
            return re.sub(r"\s+", "_", str(v)) if v not in (None, "") else "-"

        line = (time.strftime("%Y-%m-%dT%H:%M:%S") + " refusal "
                + " ".join(f"{k}={_tok(v)}" for k, v in fields))
        if path is None:
            from hermes_constants import get_hermes_home

            path = os.path.join(str(get_hermes_home()), "state", "model-route-changes.log")
        os.makedirs(os.path.dirname(str(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return True
    except Exception:  # noqa: BLE001
        logger.debug("refusal count row failed", exc_info=True)
        return False


def dead_letter_cause(rec: Dict[str, Any]) -> str:
    """The NAME a dead-letter row files under: the socket cause, else the
    floor site, else the relay-stated / text class, else ``http_<status>``,
    else ``no_evidence``. Total; never ``unclassified``."""
    if rec.get("socket_cause"):
        return str(rec["socket_cause"])
    floor = rec.get("floor") if isinstance(rec.get("floor"), dict) else {}
    if floor.get("site"):
        return str(floor["site"])
    rc = (rec.get("headers") or {}).get("x-relay-error-class")
    if rc:
        return f"relay_{rc}"
    tc = rec.get("trigger_class")
    if tc and tc != "unclassified":
        return str(tc)
    if rec.get("http_status") is not None:
        return f"http_{rec['http_status']}"
    if rec.get("exc_name"):
        return f"exc_{rec['exc_name']}"
    return "no_evidence"


# The relay's attribution fields at the top level of an error body (error-class-v2).
_RELAY_BODY_FIELDS = ("relay_error_class", "relay_error_hop", "relay_error_cause", "relay_seat")


def stash_api_error(agent: Any, api_error: BaseException,
                    status_code: Optional[int],
                    error_context: Optional[Dict[str, Any]] = None,
                    *, elapsed_s: Optional[float] = None) -> None:
    """Remember the latest failing call's evidence for the next failover.

    Never raises. The raw message is kept in memory only; what reaches disk
    is the class, a hash, and (for non-2xx error JSON) a scrubbed 160-char
    head.
    """
    try:
        response = getattr(api_error, "response", None)
        headers = (_lower_headers(getattr(response, "headers", None))
                   or _lower_headers(getattr(api_error, "relay_headers", None)))
        body = getattr(api_error, "body", None)
        if not isinstance(body, dict) and response is not None:
            # OpenAI SDK passes ``data.get("error", data)``: a relay's
            # {"error": "<token>"} arrives as the bare string. Recover the
            # JSON dict so the rider keeps the error head (err_head).
            try:
                _json = response.json()
                if isinstance(_json, dict):
                    body = _json
            except Exception:  # noqa: BLE001
                pass
        elif isinstance(body, dict) and response is not None \
                and not all(k in body for k in _RELAY_BODY_FIELDS):
            # t_d1de29dd (Prism #600 b6e44a030650): ``error`` was an object, so the
            # SDK kept only it and dropped the relay's top-level hop/cause fields.
            try:
                _json = response.json()
                if isinstance(_json, dict) and _json.get("error") == body:
                    extra = {k: _json[k] for k in _RELAY_BODY_FIELDS
                             if k in _json and k not in body}
                    if extra:
                        body = {**body, **extra}
            except Exception:  # noqa: BLE001
                pass
        msg = ""
        if isinstance(error_context, dict):
            msg = str(error_context.get("message") or "")
        if not msg:
            msg = str(api_error)
        # Notice-only reset evidence, never the harness's sticky cooldown.
        from agent.agent_runtime_helpers import extract_api_error_context
        from agent.credential_pool import _parse_absolute_timestamp

        quota_reset_at, reset_context = None, {}
        if isinstance(api_error, Exception):
            try:
                reset_context = extract_api_error_context(api_error)
                quota_reset_at = _parse_absolute_timestamp(reset_context.get("reset_at"))
                if quota_reset_at is not None:
                    import datetime  # rejects malformed/non-finite/out-of-range upstream timestamps
                    datetime.datetime.fromtimestamp(quota_reset_at, datetime.timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                quota_reset_at = None
        agent._pending_fallback_error = {
            "at": time.monotonic(),
            "quota_reset_at": quota_reset_at,
            "reset_is_retry_hint": bool(reset_context.get("reset_is_retry_hint")),  # a Retry-After, not a reset
            "status": status_code if isinstance(status_code, int) else None,
            "text": msg[:2000],
            "headers": {k: v for k, v in headers.items()
                        if k in ("x-relay-error-class", "x-relay-error-hop",
                                 "x-relay-error-cause",
                                 "x-relay-quota-window",
                                 "x-relay-seat", "x-pool-served-by",
                                 "x-pool-unreachable",
                                 "x-pool-route-id", "retry-after",
                                 "x-relay-eligible", "x-pool-other-eligible",
                                 "x-pool-fable-allowance",
                                 # t_b0c67f3e: pool-wide refusal numbers.
                                 "x-pool-seats-total", "x-pool-seats-eligible",
                                 "x-pool-seats-busy", "x-pool-inflight",
                                 "x-pool-inflight-max", "x-pool-ineligible-reasons",
                                 "x-ratelimit-limit", "x-ratelimit-remaining",
                                 "x-ratelimit-reset")},
            "body": body if isinstance(body, dict) else None,
            "exc": type(api_error).__name__,
            # The lane that answered (t_64f7789f): a claude-duet body's generic
            # error.type names its class only on that lane.
            "provider": str(getattr(agent, "provider", "") or "") or None,
            "endpoint": _endpoint(api_error),
            # t_b2e9ef12: the socket cause the SDK wrapper hides, the chain it
            # came from, and how long the call ran. Dead-letter only.
            "socket_cause": socket_cause(api_error),
            "exc_chain": exc_chain(api_error),
            "elapsed_s": _round_s(elapsed_s),
            # Dead-letter evidence (t_a716610d), in memory until a floor rider
            # renders; scrubbed by note_unclassified before it reaches disk.
            "dl_headers": _dead_letter_headers(headers),
            "dl_body": _raw_body_text(response, body, msg),
            "local_refusal": local_refusal(api_error),
        }
        if type(api_error).__name__ == _BUDGET_CUT_EXC:
            # t_778185f3: the lane that was cut, the budget clock, and the relay
            # attribution headers seen before the cut (``{}``: cut before headers).
            cut_headers = _lower_headers(getattr(api_error, "pool_headers", None))
            agent._pending_fallback_error["budget_cut"] = {
                "lane": getattr(api_error, "lane", None),
                "elapsed_s": _round_s(getattr(api_error, "elapsed_s", None)),
                "headers_seen": bool(cut_headers),
                "seat": served_by_seat(cut_headers),
                "route_id": cut_headers.get("x-pool-route-id"),
            }
        pend = agent._pending_fallback_error
        # t_94a2b0e4: the attempt block's first error is the cause; a later timer
        # never overwrites it, and the relay attribution is carried to the row.
        from agent import fallback_cause

        fallback_cause.note_error(agent, pend, api_error, headers)
        if pend["status"] is None:
            # t_b2e9ef12: a no-status failure used to log nothing parseable.
            logger.warning(
                "provider call failed without HTTP status: exc=%s socket_cause=%s "
                "endpoint=%s elapsed_s=%s chain=%s",
                pend["exc"], pend["socket_cause"], pend["endpoint"],
                pend["elapsed_s"], ">".join(pend["exc_chain"]))
    except Exception:  # noqa: BLE001
        logger.debug("fallback ledger: stash failed", exc_info=True)


def _endpoint(api_error: BaseException) -> Optional[str]:
    """``host:port`` the failing call was sent to (the request URL), or None.
    t_21bba7dc: a connection drop on a relay lane names the relay it hit."""
    try:
        req = getattr(api_error, "request", None)
        if req is None:
            req = getattr(getattr(api_error, "response", None), "request", None)
        url = getattr(req, "url", None)
        host = getattr(url, "host", None)
        if not host:
            return None
        port = getattr(url, "port", None)
        return f"{host}:{port}" if port else str(host)
    except Exception:  # noqa: BLE001
        return None


RELAY_PROBE_TIMEOUT_S = 0.3


def probe_listener(addr: Optional[str], timeout: float = RELAY_PROBE_TIMEOUT_S) -> Optional[bool]:
    """TCP-connect ``host:port``: True = something is listening, False = not,
    None = no address to probe. Never raises."""
    if not addr or ":" not in addr:
        return None
    try:
        import socket

        host, _, port = addr.rpartition(":")
        with socket.create_connection((host.strip("[]"), int(port)), timeout=timeout):
            return True
    except Exception:  # noqa: BLE001
        return False


def _note_relay_conn(row: Dict[str, Any], pending: Optional[Dict[str, Any]]) -> None:
    """t_21bba7dc: a conn failover on a relay lane with no hop/seat evidence
    never reached a seat. Record the address it hit and whether the listener
    is back now (in memory for the notice only; not ledger columns)."""
    try:
        from agent.fallback_policy import relay_conn_without_evidence

        if not relay_conn_without_evidence(row):
            return
        addr = (pending or {}).get("endpoint")
        if addr and not row.get("relay_addr"):
            row["relay_addr"] = addr
        if "relay_up" not in row:
            up = probe_listener(row.get("relay_addr"))
            row["relay_up"] = up
            if up:
                row["relay_up_ts"] = time.time()
    except Exception:  # noqa: BLE001
        logger.debug("fallback ledger: relay conn note failed", exc_info=True)


_SEAT_UNSTATED = frozenset(("", "unknown", "none"))


def relay_hop_seat(headers: Any, body: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(hop, seat)`` the relay stated for a failed call (error-class-v2).

    ``x-relay-error-hop`` / ``x-relay-seat`` first, then ``relay_error_hop`` /
    ``relay_seat`` in the SSE error body (top level or inside ``error``, same
    shapes as :func:`relay_error_class`). The hop comes back in the notice
    enum (``fallback_policy.normalize_hop``); an unstated seat (the relay
    sends ``none`` when it has none) is None. Never raises.
    """
    hop = seat = None
    try:
        h = _lower_headers(headers)
        raw_hop, raw_seat = h.get("x-relay-error-hop"), h.get("x-relay-seat")
        if isinstance(body, dict):
            inner = body.get("error") if isinstance(body.get("error"), dict) else {}
            if not raw_hop:
                raw_hop = body.get("relay_error_hop") or inner.get("relay_error_hop")
            if not raw_seat:
                raw_seat = body.get("relay_seat") or inner.get("relay_seat")
        if isinstance(raw_hop, str) and raw_hop.strip():
            from agent.fallback_policy import normalize_hop

            hop = normalize_hop(raw_hop)
        if isinstance(raw_seat, str) and raw_seat.strip().lower() not in _SEAT_UNSTATED:
            seat = raw_seat.strip()
    except Exception:  # noqa: BLE001
        return None, None
    return hop, seat


def fable_allowance(headers: Any) -> Optional[dict]:
    """The relay's shared-snapshot Fable allowance (``x-pool-fable-allowance:
    <exhausted>/<of>; earliest_reset=<iso|none>``, claude-pool t_c61937cd) as
    ``{exhausted, of, earliest_reset}`` (epoch or None), else None. Junk ->
    None. Never raises."""
    try:
        v = (_lower_headers(headers).get("x-pool-fable-allowance") or "").strip()
        counts, _, rest = v.partition(";")
        n, _, m = counts.strip().partition("/")
        if not (n.isdigit() and m.isdigit()) or int(m) <= 0:
            return None
        reset = None
        key, _, val = rest.strip().partition("=")
        if key == "earliest_reset" and val and val != "none":
            import datetime as _d
            reset = _d.datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        return {"exhausted": int(n), "of": int(m), "earliest_reset": reset}
    except Exception:  # noqa: BLE001
        return None


def relay_next_seat_in_s(headers: Any) -> Optional[float]:
    """Seconds until the relay's next seat recovers, else None.

    A relay ``quota_seat`` carries ``Retry-After = next_seat_in_s`` (claude-pool
    ``_quota_class``, spec D2): the pool is out only until that seat frees. Any
    other class, or no/junk Retry-After, -> None. Never raises."""
    try:
        h = _lower_headers(headers)
        if (h.get("x-relay-error-class") or "").strip() != "quota_seat":
            return None
        from agent.retry_utils import parse_retry_after_seconds

        s = parse_retry_after_seconds(h.get("retry-after"))
        return float(s) if s is not None and 0 < s < float("inf") else None
    except Exception:  # noqa: BLE001
        return None


def pool_eligible(headers: Any) -> Optional[int]:
    """Eligible seat count the relay stated with a failed call
    (``x-pool-other-eligible``: seats other than the one that failed, sent on
    every relay error; else v2 ``x-relay-eligible``), else None. ``?`` or junk
    -> None. Never raises."""
    h = _lower_headers(headers)
    v = (h.get("x-pool-other-eligible") or "").strip()
    if v.isdigit():
        return int(v)
    # v2 counts every eligible seat, the failing one included: only 0 proves
    # there was no other.
    v = (h.get("x-relay-eligible") or "").strip()
    return 0 if v == "0" else None


def served_by_seat(headers: Any) -> Optional[str]:
    """Seat in ``x-pool-served-by`` (claude-pool emits it on EVERY response,
    upstream 4xx passthrough included); None when absent or ``none``/``unknown``."""
    s = _lower_headers(headers).get("x-pool-served-by", "").strip()
    return s if s and s.lower() not in _SEAT_UNSTATED else None


PROVIDER_MESSAGE_MAX = 120


def _error_obj(body: Any) -> Dict[str, Any]:
    """The vendor error object: OpenAI SDK passes the inner ``error`` dict as
    ``body``; other SDKs pass the whole ``{"error": {...}}`` envelope."""
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def provider_error_detail(provider: Any, body: Any, headers: Any = None,
                          http_status: Optional[int] = None) -> Tuple[Optional[str], Optional[str]]:
    """``(message, scope)`` a non-relay provider stated for a failed call.

    ``message`` is the vendor's own ``error.message``, scrubbed and cut to
    :data:`PROVIDER_MESSAGE_MAX` chars. ``scope`` says WHOSE limit tripped on
    an OpenRouter 429 (t_a8dc8b21): ``byok`` (the upstream provider's own
    key, "custom key used"), ``upstream`` (``metadata.provider_name`` /
    ``provider_code`` set), ``platform`` (OpenRouter's own limiter:
    ``metadata.error_type=rate_limit_exceeded`` or X-RateLimit headers), or
    ``credits`` for an OpenRouter 402. None when the body says nothing.
    Never raises.
    """
    try:
        err = _error_obj(body)
        raw = err.get("message")
        msg = None
        if isinstance(raw, str) and raw.strip():
            msg = _scrub(" ".join(raw.split()))
            if len(msg) > PROVIDER_MESSAGE_MAX:
                msg = msg[:PROVIDER_MESSAGE_MAX - 1].rstrip() + "…"
            msg = msg or None
        scope = None
        if str(provider or "").strip().lower() == "openrouter":
            meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
            h = _lower_headers(headers)
            low = raw.lower() if isinstance(raw, str) else ""
            if http_status == 402:
                scope = "credits"
            elif http_status == 429 or "rate limit" in low:
                if "custom key" in low or meta.get("is_byok") is True:
                    scope = "byok"
                elif meta.get("provider_name") or meta.get("provider_code"):
                    scope = "upstream"
                elif (meta.get("error_type") == "rate_limit_exceeded"
                      or any(k.startswith("x-ratelimit-") for k in h)):
                    scope = "platform"
        return msg, scope
    except Exception:  # noqa: BLE001
        return None, None


def clear_pending(agent: Any) -> None:
    try:
        agent._pending_fallback_error = None
    except Exception:  # noqa: BLE001
        pass
    from agent import fallback_cause

    fallback_cause.clear(agent)


def _consume_pending(agent: Any) -> Optional[Dict[str, Any]]:
    pending = getattr(agent, "_pending_fallback_error", None)
    try:
        agent._pending_fallback_error = None
    except Exception:  # noqa: BLE001
        pass
    if not isinstance(pending, dict):
        return None
    if time.monotonic() - float(pending.get("at") or 0) > _PENDING_MAX_AGE_S:
        return None
    return pending


def _reason_value(reason: Any) -> Optional[str]:
    if reason is None:
        return None
    return str(getattr(reason, "value", reason))


_ROUTE_KEYS = frozenset({"kind", "session_id", "from_provider", "from_model",
                         "to_provider", "to_model"})


def policy_fields(row: Any) -> Optional[Dict[str, Any]]:
    """A ``fp.recovery_row`` minus its route/identity keys, for ``extra``.

    The policy row's from-route is ``state.fallback_*`` (the route the sticky
    episode armed on), which is stale after a fallback#1->#2 walk (B1 skips the
    re-arm). The caller's live served route must win (t_abad4e80)."""
    if not isinstance(row, dict):
        return None
    return {k: v for k, v in row.items() if k not in _ROUTE_KEYS}


def build_row(agent: Any, kind: str, *, from_provider: Any, from_model: Any,
              to_provider: Any, to_model: Any, reason: Any = None,
              error_context: Optional[Dict[str, Any]] = None,
              cooldown_s: Optional[float] = None,
              consume: bool = True,
              extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Assemble one ledger row (pure except for consuming the pending slot).

    ``extra`` carries the Phase 2 policy fields (``sticky_until_epoch``,
    ``return_branch``, ``dwell_s``, ``notice_text``, …); its keys win."""
    pending = _consume_pending(agent) if consume else None
    # t_94a2b0e4 (spec §F1/§F2): the attempt block's first error, and the relay
    # attribution carried across it. A block that ended on a harness timer is
    # classified and rendered from its first error; the timer only ends the wait.
    from agent import fallback_cause

    cause, carry = (fallback_cause.take(agent) if consume and kind == "failover"
                    else (None, {}))
    timer_pending = pending if (pending and pending.get("exc") in fallback_cause.TIMER_EXCS
                                and cause is not None) else None
    pending = fallback_cause.effective(pending, cause)
    status = pending.get("status") if pending else None
    headers = pending.get("headers") if pending else {}
    body = pending.get("body") if pending else None
    text = (pending.get("text") if pending else None) or (
        str((error_context or {}).get("message") or "") or None)
    reason_s = _reason_value(reason)
    if timer_pending is not None and cause.reason:
        reason_s = cause.reason
    if kind == "failover":
        trigger_class, class_source = classify_trigger(
            text=text, http_status=status, headers=headers, body=body,
            exc_name=pending.get("exc") if pending else None, reason=reason_s,
            floor=pending.get("floor") if pending else None,
            provider=(pending.get("provider") if pending else None) or str(from_provider or ""))
        # Record the class the policy acted on: on a direct pin the seat IS
        # the provider, so a seat quota is quota_model (fp.lane_class; the
        # sticky writer already arms with it). Without this the ledger said
        # quota_seat while the cooldown was quota_model's (t_246ce7d6).
        try:
            from agent.fallback_policy import lane_class

            trigger_class = lane_class(trigger_class, str(from_provider or ""), text)[0]
        except Exception:  # noqa: BLE001
            pass
    else:
        trigger_class, class_source = None, None
    err_head = None
    if kind == "failover" and text and isinstance(status, int) and isinstance(body, dict) \
            and (status >= 400 or in_stream_error_body(body)):
        err_head = _scrub(text)[:ERR_HEAD_MAX] or None
    turn_id = str(getattr(agent, "_current_turn_id", "") or "") or None
    session_id = str(getattr(agent, "session_id", "") or "") or None
    if session_id is None and turn_id:
        session_id = turn_id.split(":", 1)[0]
    seq = None
    try:
        counters = getattr(agent, "_api_call_seq_by_turn", None)
        if isinstance(counters, dict) and turn_id in counters:
            seq = int(counters[turn_id])
    except Exception:  # noqa: BLE001
        seq = None
    row = {
        "seq": seq,
        "ts": time.time(),
        "session_id": session_id,
        "turn_id": turn_id,
        "from_provider": str(from_provider or "") or None,
        "from_model": str(from_model or "") or None,
        "to_provider": str(to_provider or "") or None,
        "to_model": str(to_model or "") or None,
        "kind": kind,
        "reason": reason_s,
        "trigger_class": trigger_class,
        "class_source": class_source,
        "http_status": status,
        "relay_synthetic": 1 if (headers or {}).get("x-pool-unreachable") else 0,
        "route_id": (headers or {}).get("x-pool-route-id"),
        "err_hash": (floor_err_hash((pending or {}).get("floor"))
                     if trigger_class == INVALID_RESPONSE_CLASS
                     else err_hash(text) if kind == "failover" else None),
        "err_head": err_head,
        "cooldown_s": float(cooldown_s) if isinstance(cooldown_s, (int, float)) else None,
        # Phase 2 (sticky policy) fills this through ``extra``.
        "sticky_until_epoch": None,
        **{k: v for k, v in (extra or {}).items() if k not in ("kind",)},
    }
    if kind == "failover":
        # §4.8: a pooled relay states hop/seat in its error-class-v2 headers
        # (or SSE error fields). Recorded values (``extra``) win.
        # t_a8dc8b21: a non-relay provider's own error text and, for
        # OpenRouter, whose limit tripped. In memory for the notice only
        # (not ledger columns); the rendered notice_text carries it.
        if pending and pending.get("quota_reset_at") is not None:
            row["quota_reset_at"] = pending["quota_reset_at"]  # notice only
        p_msg, p_scope = provider_error_detail(from_provider, body, headers, status)
        if p_msg and not row.get("provider_message"):
            row["provider_message"] = p_msg
        if p_scope and not row.get("provider_scope"):
            row["provider_scope"] = p_scope
        r_hop, r_seat = relay_hop_seat(headers, body)
        synthetic = relay_synthetic_error(body, text)
        if not r_hop and synthetic:
            # No error-class-v2 hop header (the lane did not negotiate v2):
            # the relay-synthetic body names the hop (t_6eddafcd).
            from agent.fallback_policy import normalize_hop

            r_hop = normalize_hop(RELAY_SYNTHETIC_HOP[synthetic])
        if synthetic and not row.get("relay_error"):
            row["relay_error"] = synthetic
        if trigger_class == "unclassified" and is_stale_giveup(text):
            row["stale_giveup"] = 1   # notice only, not a ledger column (t_11b1ba0e)
        if r_hop and not row.get("hop"):
            row["hop"] = r_hop
        # t_ee435256: the lane door (hop ``front``) refused with its own stated cause. Not in the
        # notice hop enum, so the cause rides on its own (notice only, not a ledger column).
        from agent.error_classifier import (_NOUS_USAGE_WINDOW_402_CODE, _extract_error_code, front_hop_cause,
                                            pin_refusal_reason)

        row["usage_window"] = _extract_error_code(body or {}) == _NOUS_USAGE_WINDOW_402_CODE  # notice only
        door = front_hop_cause(headers, body)
        if door is not None and "door_cause" not in row:
            row["door_cause"] = door
        # t_d41de21a: the relay refused the pinned seat and said why (notice only, not a
        # ledger column): the banner names that reason, not "provider overloaded".
        pin_why = pin_refusal_reason(body)
        if pin_why is None and not body and status == 503:
            # Only with no structured body: the raw text, unwrapped to its current message.
            pin_why = pin_refusal_reason(text)
        if pin_why is not None and status in (None, 503) and "pin_refusal" not in row:
            row["pin_refusal"] = pin_why
        # t_14b87c5d: refused before sending (notice only, not a ledger column).
        if pending and pending.get("local_refusal") and "local_refusal" not in row:
            row["local_refusal"] = pending["local_refusal"]
        elig = pool_eligible(headers)
        if elig is not None and "pool_eligible" not in row:
            row["pool_eligible"] = elig
        nxt = relay_next_seat_in_s(headers)
        if nxt is not None and trigger_class == "quota_seat" and "next_seat_in_s" not in row:
            row["next_seat_in_s"] = nxt   # notice only (t_18148399)
        fa = fable_allowance(headers)
        if fa is not None and "fable_allowance" not in row:
            row["fable_allowance"] = fa   # notice only, not a ledger column
        from agent.fork_ext.relay_quota import pool_pressure

        pp = pool_pressure(headers)
        if pp is not None and "pool_pressure" not in row:
            row["pool_pressure"] = pp     # notice only (t_b0c67f3e)
        if pending and pending.get("elapsed_s") is not None:
            row.setdefault("elapsed_s", pending.get("elapsed_s"))
        if not r_seat:
            # A pooled relay names the seat that answered an upstream 4xx
            # passthrough only in x-pool-served-by (no error-class-v2 headers).
            r_seat = served_by_seat(headers)
        if r_seat and (not row.get("seat") or row.get("seat") == "unknown"):
            row["seat"] = r_seat
        from agent.fallback_capability import (bridge_code_hop, bridge_error_code,
                                               body_lane_incapable_code)

        duet = duet_error(body, (pending or {}).get("provider") or str(from_provider or ""))
        code = (body_lane_incapable_code(body, text)
                if trigger_class == LANE_INCAPABLE_CLASS and not duet else None)
        if code and code.startswith("contentalias:"):
            # The DPX alias layer's codes render from their own table row
            # (fallback_capability.CONTENTALIAS_ERROR_CODES, t_40a9186f).
            code = None
        if code:
            # The body's machine code is the evidence the banner renders from, and
            # the hop is OURS: the relay stamps bridge->upstream on a bridge 400 it
            # passed through, but the bridge (tui_*) or the relay (mode_not_allowed)
            # refused the shape itself (t_1ed37625).
            row["lane_code"] = code
            row["hop"] = "relay" if code == "mode_not_allowed" else "relay→bridge"
        elif duet:
            # The claude-duet provider wrote the body (t_64f7789f): its code, type
            # and the leg that failed. Notice-only fields.
            from agent.fallback_policy import normalize_hop

            row["duet_code"], row["duet_type"] = duet
            row["hop"] = normalize_hop(duet_code_entry(*duet).hop)
        else:
            # Every other bridge machine code (fallback_capability.BRIDGE_ERROR_CODES):
            # the bridge wrote the body, so the relay's bridge->upstream hop is wrong
            # (t_5d79bfea: a 409 tui_busy rendered "(Anthropic 409)").
            bcode = bridge_error_code(body, text)
            if bcode:
                row["bridge_code"] = bcode
                row["hop"] = bridge_code_hop(bcode)
        ccode = credit_lane_code(body, text)
        if ccode:
            # The credit-lane relay wrote the body; its message names the seat
            # and the exception (t_4c447d32). Notice-only fields.
            from agent.fallback_policy import normalize_hop

            row["credit_code"] = ccode
            row["hop"] = normalize_hop(CREDIT_LANE_ERROR_CODES[ccode].hop)
            c_seat = credit_lane_seat(body, text)
            if c_seat and (not row.get("seat") or row.get("seat") == "unknown"):
                row["seat"] = c_seat
            for key, val in (("credit_exc", credit_lane_exc(body, text)),
                             ("credit_why", credit_lane_why(body, text)),
                             ("credit_pin_state", credit_pin_state(_credit_message(body, text)))):
                if val:
                    row[key] = val
            if ccode == "credit_upstream_write_failed":
                for key, val in zip(("credit_limit_s", "credit_mb"),
                                    credit_lane_upload(body, text)):
                    if val:
                        row[key] = val
                # How long the upload ran before it failed; the limit is not the
                # elapsed time when the link reset early (Prism 7271372ea8e6).
                m_el = _CREDIT_ELAPSED_RE.search(_credit_message(body, text))
                if m_el:
                    row["credit_elapsed_s"] = m_el.group(1)
        if (not row.get("hop") and not ccode and status == 200
                and anthropic_credit_refusal(body)):
            # t_2ff17f3d: Anthropic's own credit-balance refusal (its request_id),
            # relayed in-stream after a 200. A req_ id names who answered, not the
            # route: a direct API-key 400 refusal keeps its hop empty (Prism
            # 97aa866b62d0), so only the measured in-stream case is inferred.
            row["hop"] = "proxy→anthropic"
        # §4.8: a direct pin's seat and hop are knowable locally (no relay
        # headers by design, #1260). Pooled rows are left as they are.
        try:
            from agent.fallback_policy import fill_pin_evidence

            row = fill_pin_evidence(row, exc_name=pending.get("exc") if pending else None)
        except Exception:  # noqa: BLE001
            logger.debug("fallback ledger: pin seat/hop fill failed", exc_info=True)
        _note_relay_conn(row, pending)
        # t_d35beb85: a rejected billed response names its seat and route
        # from the floor (x-pool-served-by / x-pool-route-id on the 200).
        if trigger_class == INVALID_RESPONSE_CLASS:
            fl = dict((pending or {}).get("floor") or {})
            row["floor"] = fl
            if fl.get("served_by") and (not row.get("seat") or row.get("seat") == "unknown"):
                row["seat"] = fl["served_by"]
            if fl.get("route_id") and not row.get("route_id"):
                row["route_id"] = fl["route_id"]
            # t_c706fd1e: ledger columns, so the billed ladder is queryable.
            if fl.get("relay_request_ids") and not row.get("request_ids"):
                row["request_ids"] = _positional_ids(fl["relay_request_ids"])
            if isinstance(fl.get("prompt_tokens"), int):
                row.setdefault("prompt_tokens", fl["prompt_tokens"])
        # t_5d79bfea: an HTTP-200 refusal names its seat, route and hop from the
        # floor stash_refusal left (x-pool-served-by / x-pool-route-id on the 200).
        _fl = (pending or {}).get("floor") or {}
        if trigger_class == "refusal" and _fl.get("site") == REFUSAL_FLOOR_SITE:
            fl = dict(_fl)
            row["floor"] = fl
            if fl.get("served_by") and (not row.get("seat") or row.get("seat") == "unknown"):
                row["seat"] = fl["served_by"]
            if fl.get("route_id") and not row.get("route_id"):
                row["route_id"] = fl["route_id"]
            if row.get("http_status") is None:
                row["http_status"] = 200
        # t_778185f3: a wall-budget cut names the lane, the budget clock and the
        # seat (x-pool-served-by, when the relay answered headers before the cut).
        cut = (pending or {}).get("budget_cut")
        if trigger_class == NO_FIRST_BYTE_BUDGET_CLASS and isinstance(cut, dict):
            row["budget_cut"] = dict(cut)
            if cut.get("seat") and (not row.get("seat") or row.get("seat") == "unknown"):
                row["seat"] = cut["seat"]
            if cut.get("route_id") and not row.get("route_id"):
                row["route_id"] = cut["route_id"]
        # t_b2e9ef12: name what a no-status / rejected-response call died of.
        if pending:
            row.setdefault("exc_name", pending.get("exc"))
            row.setdefault("socket_cause", pending.get("socket_cause"))
            row.setdefault("floor_site", (pending.get("floor") or {}).get("site"))
        _stamp_cause_and_carry(row, cause, carry, timer_pending, observed=bool(pending))
        # Raw evidence for the dead-letter ledger (t_a716610d). Not a column.
        row["_dead_letter"] = {
            "exc": pending.get("exc") if pending else None,
            "headers": dict(pending.get("dl_headers") or {}) if pending else {},
            "body": pending.get("dl_body") if pending else None,
            "socket_cause": pending.get("socket_cause") if pending else None,
            "exc_chain": list(pending.get("exc_chain") or ()) if pending else [],
            "endpoint": pending.get("endpoint") if pending else None,
            "elapsed_s": pending.get("elapsed_s") if pending else None,
            "floor": dict(pending.get("floor") or {}) if pending else {},
        }
    return row


# The runtime's own stale-call give-up text (chat_completion_helpers raises it as a
# RuntimeError; error_classifier classes it ``timeout`` by these same two phrases). It is
# a known message, not an unknown error: the banner reads the runtime reason for it
# instead of flooring to ``unclassified error`` (t_11b1ba0e).
_STALE_GIVEUP_NEEDLES = ("consecutive stale attempts", "aborting this call")


def is_stale_giveup(text: Optional[str]) -> bool:
    t = str(text or "").lower()
    return bool(t) and all(n in t for n in _STALE_GIVEUP_NEEDLES)


# A request the harness refused LOCALLY, before any HTTP call (t_14b87c5d): the
# model-providers plugin raises PinHeaderMissing (and its subclass
# PinRouteWithdrawn) when a pinned provider's request cannot be built as a pin.
# Matched by class NAME through the MRO because the classes live in a hermes-home
# plugin this repo must not import, and they carry no marker attribute today.
# Notice only: the trigger class stays what it was, so routing is unchanged.
LOCAL_REFUSAL_EXC_NAMES = frozenset(("PinHeaderMissing",))
LOCAL_REFUSAL_MAX = 120
_FIRST_SENTENCE_RE = re.compile(r"(?<=[.!?])\s")


def local_refusal(exc: Any) -> Optional[str]:
    """The exception's first sentence (scrubbed, at most ``LOCAL_REFUSAL_MAX``
    chars) when ``exc`` is a local pre-send refusal, else None. Never raises."""
    try:
        if not any(c.__name__ in LOCAL_REFUSAL_EXC_NAMES for c in type(exc).__mro__):
            return None
        said = _scrub(" ".join(str(exc).split()))
        said = _FIRST_SENTENCE_RE.split(said, 1)[0].rstrip(".")
        if len(said) > LOCAL_REFUSAL_MAX:
            said = said[:LOCAL_REFUSAL_MAX - 1].rstrip() + "…"
        return said
    except Exception:  # noqa: BLE001
        return None


SEAT_ABSENT_NO_SEAT = "relay sent no seat"
SEAT_ABSENT_NO_HEADERS = "relay sent no headers"


def _stamp_cause_and_carry(row: Dict[str, Any], cause: Any, carry: Dict[str, Any],
                           timer_pending: Optional[Dict[str, Any]], *,
                           observed: bool = True) -> None:
    """t_94a2b0e4 (spec §F1/§F2) on one failover row.

    * seat / route id / quota window: the last relay attribution seen in the
      attempt block, when the failing call itself carried none (a timer cut).
    * ``seat_absent``: why a pooled row has no seat, in words (notice only).
    * ``cause_wait``: the block ended on a harness timer after a recorded error;
      the rider names that error and states the wait (notice only).

    With no failing call observed through ``stash_api_error`` (``observed``
    False, or an empty carry: a rejected-200 floor, a hand-built row) nothing is
    known about the relay's headers, and the row keeps ``sub unknown``."""
    carry = carry or {}
    if carry.get("seat") and (not row.get("seat") or row.get("seat") == "unknown"):
        row["seat"] = carry["seat"]
    if carry.get("route_id") and not row.get("route_id"):
        row["route_id"] = carry["route_id"]
    window = carry.get("quota_window")
    if not window and timer_pending is not None:
        # Only a row rendered FROM the cause may take the cause's window; a later,
        # different error keeps its own (Prism 5152328892a7).
        window = getattr(cause, "quota_window", None)
    if window and not row.get("quota_window"):
        row["quota_window"] = window
    if observed and carry and not row.get("seat"):
        row["seat_absent"] = SEAT_ABSENT_NO_SEAT if carry.get("relay_answered") \
            else SEAT_ABSENT_NO_HEADERS
    if timer_pending is not None and cause is not None:
        cut = timer_pending.get("budget_cut") if isinstance(timer_pending.get("budget_cut"), dict) else {}
        row["cause_wait"] = {
            "ended_by": timer_pending.get("exc"),
            "waited_s": _round_s(cause.waited_s(float(timer_pending.get("at") or time.monotonic()))),
            "slept_s": _round_s(cause.slept_s),
            "cut_lane": cut.get("lane"),
            "cut_elapsed_s": cut.get("elapsed_s"),
        }
        row.setdefault("first_err_ts", cause.at)


def write_row(row: Dict[str, Any]) -> None:
    """Best-effort insert of an already-built row (I3). Never raises."""
    try:
        from plugins.blackbox import record_fallback_event

        record_fallback_event(row)
    except Exception:  # noqa: BLE001
        logger.warning("fallback ledger write failed", exc_info=True)


def record(agent: Any, kind: str, **kwargs: Any) -> None:
    """Best-effort ledger write (I3). Never raises."""
    try:
        row = build_row(agent, kind, **kwargs)
    except Exception:  # noqa: BLE001
        logger.warning("fallback ledger row build failed", exc_info=True)
        return
    write_row(row)


def record_restore_refused(agent: Any, why: str,
                           extra: Optional[Dict[str, Any]] = None) -> None:
    """One `restore_refused` row per fallback episode (not per turn)."""
    try:
        if getattr(agent, "_fallback_restore_refused_logged", False):
            return
        agent._fallback_restore_refused_logged = True
        rt = getattr(agent, "_primary_runtime", None) or {}
        record(agent, "restore_refused",
               from_provider=getattr(agent, "provider", None),
               from_model=getattr(agent, "model", None),
               to_provider=rt.get("provider"), to_model=rt.get("model"),
               reason=why, consume=False, extra=extra)
    except Exception:  # noqa: BLE001
        logger.debug("restore_refused ledger write failed", exc_info=True)
