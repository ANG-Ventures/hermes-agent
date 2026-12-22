"""Retry utilities — jittered backoff for decorrelated retries.

Jittered delays (vs. fixed exponential) prevent thundering-herd retry spikes
when many sessions hit the same rate-limited provider concurrently.
"""

import random
import re
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

# Monotonic counter for jitter-seed uniqueness within a process; locked
# because concurrent gateway sessions retry simultaneously.
_jitter_counter = 0
_jitter_lock = threading.Lock()

# Z.AI Coding Plan's GLM-5.2 endpoint often returns 429 code 1305 ("service may be
# temporarily overloaded"). Short retries hammer the same window, so after
# ``_ZAI_CODING_OVERLOAD_SHORT_ATTEMPTS`` normal retries the wait widens progressively;
# the cap stays interactive-friendly (a TUI message should fail visibly in minutes).
# The short count is shared by ``adaptive_rate_limit_backoff`` and
# ``zai_coding_overload_retry_ceiling`` so the two cannot silently desync.
_ZAI_CODING_OVERLOAD_LONG_BACKOFF = (30.0, 60.0, 90.0, 120.0)
_ZAI_CODING_OVERLOAD_SHORT_ATTEMPTS = 3


def parse_retry_after_seconds(value_or_headers: Any) -> Optional[float]:
    """Parse a ``Retry-After`` value (numeric / HTTP-date) or a headers mapping (both casings tried) into
    seconds, clamped at 0.0; None when absent / unparseable."""
    raw = value_or_headers
    if raw is not None and not isinstance(raw, (str, int, float)):
        getter = getattr(raw, "get", None)
        if not callable(getter):
            return None
        try:
            raw = getter("Retry-After")
            if raw is None:
                raw = getter("retry-after")
        except Exception:
            return None
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    text = str(raw).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except (TypeError, ValueError):
        pass
    # HTTP-date form (RFC 7231): seconds until that instant, clamped at 0.
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:  # older stdlib returns None instead of raising
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


# Free-text "reset" grammars providers put in error bodies, tried in order. One table so the
# conversation loop's error context and the credential pool's cooldown agree on the same wait.
_QUOTA_RESET_DELAY_RE = re.compile(r"quotaResetDelay[:\s\"]+(\d+(?:\.\d+)?)(ms|s)", re.IGNORECASE)
# "Resets in 4hr 5min" (weekly usage limits), "resets in 2 hours 5 minutes", "resets in 30s".
_RESETS_IN_RE = re.compile(
    r"resets?\s+in\s+"
    r"(?:(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b\s*)?"
    r"(?:(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes)\b\s*)?"
    r"(?:(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds)\b)?", re.IGNORECASE,
)
_RETRY_AFTER_SECONDS_RE = re.compile(r"retry\s+(?:after\s+)?(\d+(?:\.\d+)?)\s*(?:sec|secs|seconds|s\b)", re.IGNORECASE)
# The plan usage-limit body field as it appears once stringified: ``'resets_in_seconds': 30995``.
_RESETS_IN_SECONDS_FIELD_RE = re.compile(r"resets_in_seconds\W{1,4}(\d+(?:\.\d+)?)", re.IGNORECASE)


def _quota_reset_seconds(m: "re.Match[str]") -> float:
    value = float(m.group(1))
    return value / 1000.0 if m.group(2).lower() == "ms" else value


def _resets_in_seconds(m: "re.Match[str]") -> Optional[float]:
    if not any(m.groups()):  # "resets in" with no unit-bearing number: not this grammar
        return None
    return float(m.group(1) or 0) * 3600 + float(m.group(2) or 0) * 60 + float(m.group(3) or 0)


# An explicit "retry after N s" wins over "resets in ..." (the credential pool's precedence):
# a body carrying both describes a short throttle inside a long quota window, and the
# shorter explicit wait is the one the provider actually asks for.
RETRY_DELAY_PATTERNS = (
    (_QUOTA_RESET_DELAY_RE, _quota_reset_seconds),
    (_RETRY_AFTER_SECONDS_RE, lambda m: float(m.group(1))),
    (_RESETS_IN_SECONDS_FIELD_RE, lambda m: float(m.group(1))),
    (_RESETS_IN_RE, _resets_in_seconds),
)


def format_reset_window(seconds: float) -> str:
    """``~9h`` / ``~45 min`` for chat copy naming when a quota window reopens (ceilinged)."""
    seconds = int(seconds)
    return f"~{-(-seconds // 3600)}h" if seconds >= 3600 else f"~{-(-seconds // 60)} min"


def reset_delay_from_message(message: str) -> Optional[float]:
    """Seconds-until-reset parsed from free-text provider error messages, or None."""
    if not message:
        return None
    for pattern, to_seconds in RETRY_DELAY_PATTERNS:
        m = pattern.search(message)
        if m and (seconds := to_seconds(m)) is not None:
            return seconds
    return None


def jittered_backoff(attempt: int, *, base_delay: float = 5.0, max_delay: float = 120.0, jitter_ratio: float = 0.5) -> float:
    """min(base * 2^(attempt-1), max_delay) + uniform jitter in
    [0, jitter_ratio * delay]. ``attempt`` is 1-based."""
    global _jitter_counter
    with _jitter_lock:
        _jitter_counter += 1
        tick = _jitter_counter

    exponent = max(0, attempt - 1)
    delay = max_delay if (exponent >= 63 or base_delay <= 0) else min(base_delay * (2 ** exponent), max_delay)

    # Seed from time + counter so coarse clocks still decorrelate.
    seed = (time.time_ns() ^ (tick * 0x9E3779B9)) & 0xFFFFFFFF
    return delay + random.Random(seed).uniform(0, jitter_ratio * delay)


def _error_text(error: Any) -> str:
    """Best-effort flattened provider error text for retry classification."""
    parts = [error, getattr(error, "message", None), getattr(error, "body", None), getattr(error, "response", None)]
    return " ".join(str(part) for part in parts if part is not None).lower()


def is_zai_coding_overload_error(*, base_url: str | None, model: str | None, error: Any) -> bool:
    """True only for the narrow Z.AI Coding Plan overload shape (429 + code
    1305 / "temporarily overloaded"), so ordinary quota 429s still fail fast."""
    text = _error_text(error)
    return (
        getattr(error, "status_code", None) == 429
        and "api.z.ai/api/coding/paas/v4" in (base_url or "").lower()
        and "glm-5.2" in (model or "").lower()
        and ("1305" in text or "temporarily overloaded" in text)
    )


def adaptive_rate_limit_backoff(
    attempt: int, *, base_url: str | None, model: str | None, error: Any, default_wait: float,
    short_attempts: int = _ZAI_CODING_OVERLOAD_SHORT_ATTEMPTS,
) -> tuple[float, str | None]:
    """``(wait_seconds, reason_label)``: ``default_wait`` for most providers; Z.AI Coding GLM-5.2 overloads keep
    ``short_attempts`` short retries, then 30→60→90→120s with light jitter. ``attempt`` is 1-based."""
    if not is_zai_coding_overload_error(base_url=base_url, model=model, error=error):
        return default_wait, None
    if attempt <= short_attempts:
        return default_wait, "zai_coding_overload_short"
    idx = min(attempt - short_attempts - 1, len(_ZAI_CODING_OVERLOAD_LONG_BACKOFF) - 1)
    base_delay = _ZAI_CODING_OVERLOAD_LONG_BACKOFF[idx]
    return jittered_backoff(1, base_delay=base_delay, max_delay=base_delay, jitter_ratio=0.2), "zai_coding_overload_long"


# Cap for a honored Retry-After, by class. A rate-limit reset window can be
# minutes (Anthropic Tier-1 input buckets reset ~171s, some providers longer),
# so 600s. A provider OVERLOAD / local-relay backpressure transient clears in
# seconds, so a much tighter 60s cap is sufficient and safer.
RETRY_AFTER_CAP_RATE_LIMIT_S = 600.0
RETRY_AFTER_CAP_OVERLOAD_S = 60.0


def _seat_recovers_within(seat_recovery_seconds: Any, wait: float) -> bool:
    """True when a pool-reported seat recovery lands inside ``wait`` seconds.

    ``None`` (the credential pool's documented "no wait information" value on
    ``next_available_at``) and any unparseable/negative-infinite value are
    treated as NOT recovering in time: on an exhausted seat the safe default is
    to release the caller toward its fallback chain, not to sleep blind.
    A non-positive recovery means the seat is already due back → in time.
    """
    if seat_recovery_seconds is None or isinstance(seat_recovery_seconds, bool):
        return False
    try:
        recovery = float(seat_recovery_seconds)
    except (TypeError, ValueError):
        return False
    if recovery != recovery:  # NaN
        return False
    return recovery <= wait


def resolve_retry_after(
    *,
    raw_value: Any,
    is_rate_limit: bool,
    is_overload: bool,
    retry_count: int,
    max_retries: int,
    seat_exhausted: bool = False,
    seat_recovery_seconds: float | None = None,
) -> float | None:
    """Decide whether to honor a server ``Retry-After`` and for how long.

    Pure function (no I/O) so the honor-policy is unit-testable in isolation
    from the conversation loop. Returns the number of seconds to wait, or
    ``None`` to fall through to the caller's jittered backoff.

    Policy:
      * Honor only for a rate-limit OR a provider overload (503/529). A
        pool-at-capacity 503 from the local relay is a self-describing
        transient that emits a bounded ``Retry-After``; honoring it beats
        blind jitter. Any other reason → ``None`` (jitter).
      * The caller activates its fallback chain at ``retry_count >=
        max_retries``, so the honor-reachable retries are ``1 .. max_retries-1``.
        Reserve the LAST reachable retry for jitter (so the fast direct-box
        fallback isn't delayed by a relay-informed wait) — but ONLY when there
        are at least TWO reachable retries to spare one. When ``max_retries==2``
        there is a single reachable retry; skipping it would make the whole
        overload feature a no-op, so it IS honored (Greptile #223 P1).
      * A non-numeric value (e.g. an HTTP-date ``Retry-After``, RFC-valid but
        not a bare number) is NOT parsed here → ``None`` (jitter). This is
        deliberate: overload/backpressure sources emit numeric seconds; date
        parsing would be scope creep.
      * ``seat_exhausted`` / ``seat_recovery_seconds`` — the caller's credential
        pool has ALREADY declared the seat this request rode exhausted and has
        nothing to rotate to, and (optionally) says how many seconds until that
        seat re-enters rotation. On a ``rate_limit`` this makes the server's
        ``Retry-After`` meaningless: the window it advertises is a per-request
        throttle hint, while the seat's real reset can be a day-plus out
        (measured 2026-09-16: a 7-day-capped sub-vps seat sent Retry-After=600
        with ~31h until reset). Sleeping the full cap guarantees the retry
        re-429s on the same dead seat and burns the caller's whole budget
        before the fallback chain is reached — 3 cron sessions, 0 output.
        So a rate-limit on an exhausted seat → ``None`` (jitter, then
        fallback), EXCEPT when the pool reports a recovery that lands within
        the honored wait: there the seat genuinely does come back inside the
        window, so honoring it still beats leaving the primary.
        ``seat_recovery_seconds=None`` means "no recovery information" (the
        pool's own contract for ``next_available_at``) and is treated as
        beyond the window — fail toward the chain, not toward a blind sleep.
        Scoped to ``rate_limit`` deliberately. An OVERLOAD Retry-After stays
        honored even on an exhausted seat: overload is a transient about the
        SERVER's capacity, not the seat's quota, its cap is already a tight
        60s, and the relay's bounded hint still beats blind jitter.
      * The honored value is clamped to a class-specific cap
        (rate-limit 600s, overload 60s) and floored at 0.

    ``retry_count`` is the caller's 1-based attempt number (incremented before
    this runs); ``max_retries`` is the retry ceiling.
    """
    if not (is_rate_limit or is_overload):
        return None
    # Past/at the fallback threshold → don't honor (defensive; the caller
    # normally activates fallback before reaching here).
    if retry_count >= max_retries:
        return None
    # Reserve the final reachable retry for a fast jitter→fallback, but only
    # when there are ≥2 reachable retries (max_retries ≥ 3) so we don't spend
    # our only reachable retry and disable the feature (Greptile #223 P1).
    if max_retries >= 3 and retry_count >= max_retries - 1:
        return None
    if raw_value in (None, ""):
        return None
    try:
        secs = float(raw_value)
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    cap = RETRY_AFTER_CAP_RATE_LIMIT_S if is_rate_limit else RETRY_AFTER_CAP_OVERLOAD_S
    wait = min(secs, cap)
    # A rate-limit Retry-After on a seat the pool has already benched is a hint
    # about a window we are no longer waiting on — honoring it sleeps the full
    # cap and wakes to the same dead seat. Fall through to jitter so the caller
    # reaches its fallback chain on THIS 429 instead of ~10 minutes later. The
    # carve-out: a pool-reported recovery landing inside the wait we were about
    # to serve anyway. Overload is excluded entirely (see docstring).
    if is_rate_limit and seat_exhausted and not _seat_recovers_within(
        seat_recovery_seconds, wait
    ):
        return None
    return wait


def stated_reset_wait_s(error_context: Any, now: float | None = None) -> float | None:
    """Seconds until the reset a rate-limit error stated about itself, else None.

    Reads ``extract_api_error_context``'s fields: ``reset_at`` (Retry-After,
    ``x-ratelimit-reset`` or the binding unified window; epoch seconds, or a small
    relative number) and ``unified_reset`` (``anthropic-ratelimit-unified-reset``
    when ``unified-status`` is ``rejected``). The longer of the two wins: both are
    the provider's own word on when this request could next succeed (t_b7884174).
    """
    if not isinstance(error_context, dict):
        return None
    now = time.time() if now is None else now
    waits = []
    for key in ("reset_at", "unified_reset"):
        raw = error_context.get(key)
        if raw is None or raw == "" or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value != value or value in (float("inf"), float("-inf")):
            continue
        waits.append(value - now if value > 1_000_000_000 else value)
    best = max(waits) if waits else None
    return best if best is not None and best > 0 else None


def reset_outlasts_turn(wait_s: float | None, budget_s: float | None) -> bool:
    """True when a stated wait cannot be served inside one turn: longer than the
    per-turn fallback wall budget (``fallback.no_first_byte_budget_seconds``), or
    than the rate-limit Retry-After cap when that budget is off (0/None). Sleeping
    such a wait only spends the turn and wakes to the same refusal (t_b7884174:
    Retry-After 375875 s, slept 600 s, then the wall budget cut the retry)."""
    if wait_s is None:
        return False
    limit = RETRY_AFTER_CAP_RATE_LIMIT_S
    if budget_s and budget_s > 0:
        limit = min(limit, float(budget_s))
    return wait_s > limit


def quota_reset_outlasts_turn(error_context: Any, budget_s: float | None) -> float | None:
    """Seconds to the stated reset when the error proves a spent quota (the account was
    refused, ``unified_reset``; or a named quota window, ``quota_window``) and that reset
    outlasts the turn; None otherwise. A long Retry-After with no such evidence stays on
    today's capped wait (tests/agent/test_relay_quota_retry_handoff.py pins it, #1979)."""
    if not isinstance(error_context, dict):
        return None
    if not (error_context.get("unified_reset") or error_context.get("quota_window")):
        return None
    wait = stated_reset_wait_s(error_context)
    return wait if reset_outlasts_turn(wait, budget_s) else None


# ── Pool-capacity (``pool_exhausted``) retry policy ───────────────────────
#
# Our claude-apr/-bpr relays answer 503 ``{"error":"no eligible sub ..."}``
# when every pooled sub is quota-reserved / capped for the requested model.
# That is a CAPACITY signal about the pool, not an auth or transport fault —
# and, crucially, leaving the provider on the first hit is not free: a
# ``fallback_providers`` switch is a HOST MOVE for a bridge-backed
# conversation, and the receiving box has no CLI session for it, so the bridge
# replays the entire history (measured 2026-09-24: 168 replays of 64k-830k
# chars on ONE sub in 10h, 52 of them inside 70 minutes, every one a session
# that left the pool the moment it saw this 503). Before this policy the loop
# gave a pool 503 the generic 2s/4s jitter and walked the chain after ~6s.
#
# Policy: stay on the SAME provider and wait for a seat, bounded by an
# attempt count (``agent.capacity_retry_attempts``) and a wall-clock budget
# (``agent.capacity_retry_max_wait_s``). Honour the relay's ``Retry-After``
# when it fits the remaining budget; a hint LONGER than the remaining budget
# means the pool has told us it will not free in time, so leave now instead
# of sleeping a wait we cannot afford. Without a header, use a slower jitter
# than the generic path (seats free on the order of tens of seconds, not
# two) clamped to the remaining budget. ``attempts == 0`` disables the policy
# (the loop's pre-existing behaviour is untouched).
CAPACITY_RETRY_DEFAULT_ATTEMPTS = 3
CAPACITY_RETRY_DEFAULT_MAX_WAIT_S = 90.0
CAPACITY_RETRY_BASE_DELAY_S = 5.0
CAPACITY_RETRY_MAX_DELAY_S = 30.0


def capacity_retry_wait(
    *,
    retry_count: int,
    max_retries: int,
    raw_retry_after: Any,
    waited_s: float,
    max_wait_s: float,
    base_delay: float = CAPACITY_RETRY_BASE_DELAY_S,
    max_delay: float = CAPACITY_RETRY_MAX_DELAY_S,
) -> Optional[float]:
    """Seconds to wait before the next SAME-provider attempt on a pool 503.

    Pure function (no I/O). Returns ``None`` when the capacity budget is spent
    and the caller should fall back NOW:

      * ``retry_count >= max_retries`` — attempt budget exhausted.
      * ``waited_s >= max_wait_s`` — wall-clock budget exhausted.
      * a numeric ``Retry-After`` larger than the remaining budget — the relay
        says the seat frees later than we are willing to wait.

    Otherwise the wait is the relay's numeric ``Retry-After`` (when present and
    positive) or a jittered backoff, and in both cases never exceeds the
    remaining budget. ``retry_count`` is the caller's 1-based attempt number
    (incremented before this runs), matching :func:`resolve_retry_after`.
    """
    if retry_count >= max_retries:
        return None
    try:
        remaining = float(max_wait_s) - float(waited_s)
    except (TypeError, ValueError):
        return None
    if remaining <= 0:
        return None
    hinted: Optional[float] = None
    if raw_retry_after not in (None, ""):
        try:
            secs = float(raw_retry_after)
        except (TypeError, ValueError):
            secs = None
        if secs is not None and secs > 0:
            hinted = secs
    if hinted is not None:
        if hinted > remaining:
            return None
        return hinted
    wait = jittered_backoff(retry_count, base_delay=base_delay, max_delay=max_delay)
    return min(wait, remaining)


def zai_coding_overload_retry_ceiling(short_attempts: int = _ZAI_CODING_OVERLOAD_SHORT_ATTEMPTS) -> int:
    """Retry-loop ceiling for the full Z.AI overload schedule: one past the last long entry,
    because the loop gives up when ``retry_count >= ceiling`` BEFORE computing the attempt's
    backoff (the default ``api_max_retries`` of 3 equals ``short_attempts``)."""
    return short_attempts + len(_ZAI_CODING_OVERLOAD_LONG_BACKOFF) + 1


# ── Local relay restart wait ──────────────────────────────────────────────
# A connection error against a LOOPBACK base_url (claude-bpr/apr, CLIProxyAPI,
# gemini-bridge on 127.0.0.1) is almost always the relay restarting under
# relay-autodeploy: the listener is gone for ~5 s, then back. The generic
# transport backoff (~2.7 s) lands both attempts inside that gap and the policy
# walks the fallback chain for a local restart. Instead: probe the port, and if
# it was down and comes back within ``fallback.local_relay_restart_wait_s``,
# retry the SAME provider/model. A timeout is not a restart signal (a hung relay
# still listens), so only connection-class errors qualify.
LOCAL_RELAY_RESTART_WAIT_DEFAULT_S = 20.0

# ── Relay deploy-drain wait (``FailoverReason.relay_draining``) ───────────
#
# claude-pool deploy = POST /admin/pool/deploy-drain: new turns get 503
# {"error":"draining-for-deploy"} + Retry-After: 15 while in-flight turns
# finish, then the relay restarts (the listener gap after that is the
# loopback-restart wait above). Every model on the relay gets the same 503,
# so a model fallback on it is pointless; wait on the SAME model instead.
# Default 300 s (t_5188f4ed). The relay's own drain TTL is 120 s (DEPLOY_DRAIN_TTL_S,
# caller-settable 10..600), but the windows the harness saw ran longer. Measured in the
# Studio's agent.log* (2026-11-16 11:55 .. 11-17 08:06, 6 drain windows on claude-alr):
# 26, 46, 42, 159, 165 and 169 s from the first 503 to the last 503 + its Retry-After.
# The 08:03:13 window's last 503 on alr was 08:05:47 and claude-dtlr still drained at
# 08:06:05, so it ran >= ~175 s, past the old 150 s wait (which then fell over to
# claude-dtlr, draining in the same deploy). 300 s is 1.7x the longest measured window;
# the bound above it is the relay's 600 s TTL clamp. The other lanes of the same pool
# drain in the same deploy, so the fallback walk skips them after the wait
# (try_activate_fallback: both lanes relay-backed).
# Config: ``fallback.relay_drain_wait_s`` (0 disables -> pre-fix overloaded policy).
RELAY_DRAIN_WAIT_DEFAULT_S = 300.0
# Poll interval when the relay sends no usable Retry-After.
RELAY_DRAIN_DEFAULT_POLL_S = 5.0

# ── Lane door 503 wait (``FailoverReason.relay_door_down``, t_ee435256) ──────
# The door in front of every pooled Claude lane answers 503 hop=front + Retry-After 1 while no
# relay is behind it, and re-probes its upstreams every 2 s; a relay standby autostart needs ~30 s
# (2026-12-01 23:16 drill: relays stopped ~40 s). Same wait as the drain, its own budget: retry
# every 2-5 s for up to 90 s, then fail over off the door.
# Config: ``fallback.relay_door_wait_s`` (0 disables the wait: fail over at once).
RELAY_DOOR_WAIT_DEFAULT_S = 90.0
RELAY_DOOR_POLL_MIN_S = 2.0
RELAY_DOOR_POLL_MAX_S = 5.0


def relay_door_poll_s(raw_retry_after: Any) -> float:
    """The door's Retry-After clamped to [2, 5] s (2 s when absent or junk)."""
    try:
        secs = float(raw_retry_after)
    except (TypeError, ValueError):
        secs = RELAY_DOOR_POLL_MIN_S
    if secs != secs:  # NaN
        secs = RELAY_DOOR_POLL_MIN_S
    return min(max(secs, RELAY_DOOR_POLL_MIN_S), RELAY_DOOR_POLL_MAX_S)


def relay_drain_wait(
    *,
    raw_retry_after: Any,
    waited_s: float,
    max_wait_s: float,
    default_poll_s: float = RELAY_DRAIN_DEFAULT_POLL_S,
) -> Optional[float]:
    """Seconds to sleep before re-trying the SAME model on a draining relay.

    Pure. ``None`` when the wall-clock budget is spent (caller hands off to the
    retries-exhausted -> fallback branch). Otherwise the relay's numeric
    ``Retry-After`` (or ``default_poll_s``) clamped to the remaining budget.
    Unlike :func:`capacity_retry_wait` a long hint is clamped, not a reason to
    leave: the drain is bounded by the relay itself.
    """
    try:
        remaining = float(max_wait_s) - float(waited_s)
    except (TypeError, ValueError):
        return None
    if remaining <= 0:
        return None
    wait = float(default_poll_s)
    if raw_retry_after not in (None, ""):
        try:
            secs = float(raw_retry_after)
        except (TypeError, ValueError):
            secs = None
        if secs is not None and secs > 0:
            wait = secs
    return min(wait, remaining)
LOCAL_RELAY_MAX_RECOVERIES_PER_TURN = 3

_LOCAL_RELAY_CONN_ERROR_NAMES = frozenset({
    "APIConnectionError", "ConnectError", "ConnectionError",
    "ConnectionRefusedError", "ConnectionResetError", "ConnectionAbortedError",
    "RemoteProtocolError", "ServerDisconnectedError", "BrokenPipeError",
    "ReadError",
})


def _loopback_host_port(base_url: Any) -> Optional[tuple]:
    """``(host, port)`` when *base_url* points at a loopback listener, else None."""
    if not base_url or not isinstance(base_url, str):
        return None
    try:
        import ipaddress
        from urllib.parse import urlsplit

        parts = urlsplit(base_url.strip())
        host = (parts.hostname or "").lower()
        if not host:
            return None
        if host != "localhost":
            try:
                if not ipaddress.ip_address(host).is_loopback:
                    return None
            except ValueError:
                return None
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return host, int(port)
    except Exception:
        return None


def is_loopback_base_url(base_url: Any) -> bool:
    return _loopback_host_port(base_url) is not None


def is_local_relay_restart_candidate(error: Any, base_url: Any) -> bool:
    """Connection-class error (NOT a timeout) against a loopback base_url."""
    if not is_loopback_base_url(base_url):
        return False
    name = type(error).__name__
    if "Timeout" in name:
        return False
    if name in _LOCAL_RELAY_CONN_ERROR_NAMES:
        return True
    return isinstance(error, ConnectionError) and not isinstance(error, TimeoutError)


def _tcp_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_local_relay(
    base_url: str,
    max_wait_s: float,
    *,
    poll_s: float = 1.0,
    probe: Any = None,
    sleep: Any = None,
    should_abort: Any = None,
) -> tuple:
    """Poll the loopback listener behind *base_url* until it accepts a TCP
    connection or *max_wait_s* elapses.

    Returns ``(recovered, waited_s)``. ``recovered`` is True only when the port
    was observed DOWN at least once and then came back: a listener that is up on
    the first probe did not restart, so the error is not ours to absorb and the
    caller keeps its existing retry/fallback behaviour.
    """
    hp = _loopback_host_port(base_url)
    if hp is None or max_wait_s <= 0:
        return False, 0.0
    probe = probe or (lambda: _tcp_listening(*hp))
    sleep = sleep or time.sleep
    if probe():
        return False, 0.0
    waited = 0.0
    while waited < max_wait_s:
        if should_abort is not None and should_abort():
            return False, waited
        step = min(poll_s, max_wait_s - waited)
        sleep(step)
        waited += step
        if probe():
            return True, waited
    return False, waited


# A wait longer than this is one a person feels: a non-rate-limit Retry-After this long is announced
# when it starts, and on the Nous free tier an attended session ends the turn instead of sitting through it.
LIVE_RETRY_WAIT_CAP_S = 60.0
# Anthropic Tier 1 input-token buckets reset in ~171s, so a 120s cap re-tripped the limit; 600s
# covers realistic provider windows while still rejecting pathological values (#26293).
RETRY_AFTER_CAP_S = 600.0


def provider_retry_after_seconds(error: Any) -> Optional[float]:
    """Provider-declared cooldown: the ``Retry-After`` header, else a ``retry_after`` body field
    (top level or nested under ``error``). None when absent, unparseable or zero: a zero or expired
    cooldown carries no usable wait, and treating it as one would hot-loop the provider."""
    value = parse_retry_after_seconds(getattr(getattr(error, "response", None), "headers", None))
    if value is None:
        body = getattr(error, "body", None)
        if isinstance(body, dict):
            nested = body.get("error")
            value = parse_retry_after_seconds((nested if isinstance(nested, dict) else body).get("retry_after"))
    return value if value is not None and value > 0 else None
