"""Harness fallback policy (same-family fallback spec rev12, §4.1-4.3, §4.8).

Pure policy core. Hot-path wiring (``try_activate_fallback``,
``restore_primary_runtime``, the gateway pre-run rebuild site and
``_emit_fallback_announce``) calls into this module; nothing here mutates an
agent's client or provider.

* §4.1 class -> cooldown table and the per-class doubling formula.
* §4.2 sticky writer: arms only when the failing (provider, model) IS the
  primary (pass-1 B1), keeps ``n_c`` hysteresis, the ``fallback_failed``
  anti-loop (``ff_disabled_until``), fallback-side write-through fields.
* §4.3 the single return gate :func:`restore_allowed` (``warm_seat``,
  ``fallback_cold``, ``compaction`` after ``until``; ``fallback_failed``
  mid-turn), D6 warm-seat return included, plus the warm-seat spec §4.4 gate
  (:func:`warm_gate`: return-now half on enforce, refusal half + hard cap on
  shadow/enforce in the ``warm_refusal_ab_pct`` session arm).
* The rebuild decision (:func:`decide_rebuild`) behind
  ``resume_sticky_fallback`` and the target-entry lookup.
* §4.8 cause and recovery riders (:func:`format_cause_rider`,
  :func:`format_recovery_rider`) and the head-label override.

Every read of sticky state goes through ``fallback_sticky_store.get`` (the
single accessor).
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import logging
import random
import re
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from agent import fallback_sticky_store as _store_mod
from agent.error_classifier import _CONTEXT_OVERFLOW_PATTERNS, FailoverReason
from agent.fallback_sticky_store import StickyKey, StickyState, StickyStore, StoreUnreadable
from agent.lane_facts import lane_of, pool_capabilities, table_is_trusted
from agent.relay_lanes import box_pin, is_relay_pinned
from agent.route_reasons import CLASS_PHRASES, CONNECT_FAILED, FAILOVER_PHRASES, refusal_phrase

logger = logging.getLogger(__name__)

# ── §4.1 vocabulary (identical to Phase 1 fallback_events.TRIGGER_CLASSES) ──
TRIGGER_CLASSES = (
    "conn", "pool_pressure", "quota_model", "quota_seat", "rate_upstream",
    "refusal", "auth", "provider_invalid_response", "lane_incapable",
    "no_first_byte_budget", "payload_too_large", "unclassified",
)
LANE_INCAPABLE_CLASS = "lane_incapable"
# Too large for the route: compacted and retried on the same provider (t_fdacd530).
PAYLOAD_TOO_LARGE_CLASS = "payload_too_large"
PAYLOAD_TOO_LARGE_CAUSE = "prompt too large"
NO_FIRST_BYTE_BUDGET_CLASS = "no_first_byte_budget"
INVALID_RESPONSE_CLASS = "provider_invalid_response"
# Classes the sticky writer arms (one clock: _sticky.until_epoch).
# ``no_first_byte_budget`` (t_3e4fa6ef): a wall-budget cut is a primary failure
# too. Unarmed, the next turn restored the lane that just held the turn 600 s
# with no byte (alr->dtlr->alr, 2026-10-13 11:47-12:01), churning the warm
# fallback cache. It borrows conn's cooldown row and the warm-seat return gate.
STICKY_CLASSES = frozenset({"conn", "pool_pressure", "quota_seat", "quota_model",
                            NO_FIRST_BYTE_BUDGET_CLASS})
# Classes that still reach apply_quota_gate / the legacy arm block. On a
# relay provider quota_seat, conn and pool_pressure skip both (§4.1 plumbing).
QUOTA_GATE_CLASSES = frozenset({"quota_model", "rate_upstream", "refusal", "unclassified"})
# §4.3 fallback_failed: quota classes only.
FALLBACK_FAILED_CLASSES = frozenset({"quota_seat", "quota_model", "rate_upstream"})
# Transient causes (connection drop / timeout). Their cooldown is a retry
# delay, not a real quota window: a restart never resumes one, and on a
# primary with no seat signal (not relay, not direct pin) the episode returns
# on the ``transient`` branch once ``until`` passes (t_b2e9bb23: a host network
# blip pinned an OpenRouter-primary session to its fallback for 90 min because
# warm_seat is unreachable for a non-relay primary and an active user never
# lets the fallback go cold). Relay primaries keep the warm-seat gate.
TRANSIENT_CLASSES = frozenset({"conn"})
# Classes that return on the ``transient`` branch once ``until`` passes on a
# primary with no seat signal. Unlike TRANSIENT_CLASSES a budget cut still
# resumes across a rebuild: the lane stalled, it did not drop one connection.
UNSEATED_RETURN_CLASSES = TRANSIENT_CLASSES | {NO_FIRST_BYTE_BUDGET_CLASS}
TRANSIENT_BRANCH = "transient"
USER_ROUTE_BRANCH = "user_route"
# A relay pin (``claude-dtlx-7``) refused for quota or capacity has no seat signal (no
# /eligibility, not a direct pin): once the cooldown passes, the primary is
# retried; a seat still out refuses at once and re-arms the cooldown (t_b163e2e6).
# pool_pressure: claude-dtlx-0, "pinned sub unavailable: capacity", 5 min cooldown,
# held 3 h 10 min on its fallback (2026-12-08, t_50251747). A box-pin name that dials the
# relay (``claude-apx-0``) is refused for capacity by that relay, so it returns the same way.
PIN_COOLDOWN_BRANCH = "pin_cooldown"
PIN_COOLDOWN_CLASSES = frozenset({"quota_seat", "quota_model", "pool_pressure"})
# The credit-lane relay (claude-elr, openai-elr, or any name it is configured
# under) has no seat signal either. An episode armed by its own relay code
# (StickyState.credit_code: credit_lane_exhausted -> quota_model,
# credit_lane_off -> pool_pressure) retries the lane once the cooldown passes; a
# lane still dry refuses at once and re-arms with a doubled cooldown. The same
# code arms and retries, so no provider-name list (t_0acbfa66, Prism c86de1ea0efd).
CREDIT_COOLDOWN_BRANCH = "credit_cooldown"
CREDIT_COOLDOWN_CLASSES = frozenset({"quota_model", "pool_pressure"})
# claude-duet has no seat signal either. Its refusals (NO_SLOT, KILL_SWITCH, a
# lane refusal: nothing sent) class pool_pressure; once that cooldown passes the
# next turn retries the lane, and a lane still refusing answers 503 at once and
# re-arms with a doubled cooldown (t_64f7789f). Its conn class returns on the
# transient branch already.
DUET_COOLDOWN_BRANCH = "duet_cooldown"
DUET_COOLDOWN_CLASSES = frozenset({"pool_pressure"})

MIN = 60.0
HOUR = 3600.0
# Not the fork warm bound (tools/delegate_tool_fork.fork_warm_bound_s): another feature, same figure.
WARM_SEAT_MAX_AGE_S = 55 * MIN
FALLBACK_COLD_S = 60 * MIN
BOUND_EXPIRES_MIN_S = 60.0
ELIGIBILITY_STALE_S = 300.0
ELIGIBILITY_TIMEOUT_S = 0.5
WARM_REFUSAL_AB_PCT_DEFAULT = 50.0
N_C_WINDOW_S = HOUR          # consecutive failures within 1h of the previous restore
N_C_RESET_AFTER_S = 30 * MIN  # primary served successfully for 30 min
LEGACY_DEFAULT_COOLDOWN_S = 60.0
WINDOW_CEILING_7D_S = 7 * 24 * HOUR
WINDOW_CEILING_DEFAULT_S = 6 * HOUR


class ClassCooldown(NamedTuple):
    base_s: Optional[float]   # None -> derived from retry_after at the call site
    ceiling_s: float


# §4.1 "On fallback: cooldown" column. refusal / rate_upstream / auth /
# unclassified are absent on purpose: they keep today's formula and the shared
# 60 s default in _primary_cooldown_seconds (B3).
COOLDOWN_TABLE: Dict[str, ClassCooldown] = {
    "conn": ClassCooldown(120.0, 30 * MIN),
    "pool_pressure": ClassCooldown(None, 5 * MIN),   # base = Retry-After (2 s if absent)
    "quota_seat": ClassCooldown(None, 30 * MIN),     # base = max(60 s, retry_after)
    "quota_model": ClassCooldown(6 * HOUR, 24 * HOUR),
}
COOLDOWN_TABLE[NO_FIRST_BYTE_BUDGET_CLASS] = COOLDOWN_TABLE["conn"]


def direct_pin(provider: Optional[str]) -> Optional[Tuple[str, int]]:
    """``('b', 16)`` for ``claude-bpx-16`` (``a``/``b``/``c`` = apx/bpx/cpx);
    None for relay / other providers."""
    return box_pin(provider)


def is_direct_pin(provider: Optional[str]) -> bool:
    return direct_pin(provider) is not None


def pool_can(provider: Optional[str], capability: str) -> bool:
    """Whether ``provider`` is a pool whose row in the lane table lists ``capability``.

    A seat pin is always False. Its record repeats its pool's list, but a pin dials one seat, so the
    pool's answers do not apply to it; a pin the record knows too little about (``claude-dslx-N`` when
    its publish failed) is therefore never read as lacking something."""
    return capability in pool_capabilities(provider)


def has_seat_signal(provider: Optional[str]) -> bool:
    """Whether ``warm_seat`` can ever be evaluated for this primary: a relay
    lane (``/eligibility``) or a direct pin (seat == provider)."""
    return is_direct_pin(provider) or pool_can(provider, "eligibility")


def capacity_pin_on_relay(provider: Optional[str], endpoint: Optional[str]) -> bool:
    """A pin whose capacity refusal (pool_pressure) ends with its cooldown: it has no seat signal,
    or it is a box-pin name whose ``endpoint`` (the resolved URL; None: the registry default) is a
    pool relay. A box pin on its own box is False: the warm-seat rule decides (t_07f2b98b)."""
    from agent.fork_ext.relay_headers import pool_capability_lane

    return is_relay_pinned(provider) and (
        not has_seat_signal(provider) or pool_capability_lane(provider, endpoint))


# ── direct-pin seat + hop (§4.8; t_246ce7d6) ──────────────────────────────
# A direct pin carries no x-relay headers (#1260), but both fields are knowable
# locally: the seat is the box the pin names, the hop follows from whether the
# pin's own server answered (status -> it relayed Anthropic's result) or the
# client never got a response (connect / timeout).

_PIN_ROLE = {"a": "proxy", "b": "bridge", "c": "cli"}


def pin_seat(provider: Optional[str]) -> Optional[str]:
    """Seat (usage-registry key) a pin serves from; None for a pool or a name that is no lane.
    A direct pin the record does not know (no table to trust, ``claude-apx-07``) serves box N's seat."""
    facts = lane_of(provider) if table_is_trusted() else None
    if facts:
        return facts.seat
    pin = direct_pin(provider)
    if pin is None:
        return None
    return f"sub-vps-{pin[1]}" if pin[1] else "local"


_CONN_EXC = frozenset((
    "APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout",
    "ReadError", "ReadTimeout", "RemoteProtocolError", "IncompleteRead",
    "ConnectionError", "ConnectionResetError", "TimeoutError",
))


def pin_hop(provider: Optional[str], *, http_status: Any = None,
            trigger_class: Optional[str] = None,
            exc_name: Optional[str] = None) -> Optional[str]:
    """§4.8 hop inference rules 3/4 for a direct pin: a status response is
    the pin relaying Anthropic's result (``bridge→anthropic`` …); no response
    on a connection-class failure is ``client→bridge`` …; else None."""
    pin = direct_pin(provider)
    if pin is None:
        return None
    role = _PIN_ROLE[pin[0]]
    if isinstance(http_status, int) and http_status > 0:
        return f"{role}→anthropic"
    if trigger_class == "conn" or exc_name in _CONN_EXC:
        return f"client→{role}"
    return None


def fill_pin_evidence(row: Mapping[str, Any], *, exc_name: Optional[str] = None) -> Dict[str, Any]:
    """Copy of ``row`` with ``seat`` / ``hop`` filled for a direct-pin
    ``from_provider`` when they are missing. Pooled rows pass through."""
    out = dict(row)
    prov = out.get("from_provider")
    if not is_direct_pin(prov):
        return out
    if not out.get("seat") or out.get("seat") == "unknown":
        out["seat"] = pin_seat(prov)
    if not normalize_hop(out.get("hop")):
        hop = pin_hop(prov, http_status=out.get("http_status"),
                      trigger_class=out.get("trigger_class"), exc_name=exc_name)
        if hop:
            out["hop"] = hop
    return out


def _norm_pm(provider: Any, model: Any) -> Tuple[str, str]:
    return (str(provider or "").strip().lower(), str(model or "").strip())


# ── stated reset / window parsing ─────────────────────────────────────────

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def quota_window_from_text(text: Optional[str]) -> Optional[str]:
    t = (text or "").lower()
    if any(k in t for k in ("weekly", "7-day", "7 day", "7d")):
        return "7d"
    if any(k in t for k in ("5-hour", "5 hour", "5h", "session limit")):
        return "5h"
    return None


def parse_stated_reset_s(text: Optional[str], now: float,
                         tz: Optional[_dt.tzinfo] = None) -> Optional[float]:
    """Seconds until the reset stated in a cap text (``resets …``), or None.

    bpx does not forward unified-quota headers, so a direct-pin cap's reset is
    parsed from its text. Unparseable -> None (the 6h -> 24h fallback applies).
    """
    t = (text or "").lower()
    m = re.search(r"resets?\s+in\s+(?:(\d+)\s*d(?:ays?)?)?\s*(?:(\d+)\s*h(?:ours?|rs?)?)?\s*"
                  r"(?:(\d+)\s*m(?:in(?:ute)?s?)?)?", t)
    if m and any(m.groups()):
        d, h, mi = (int(g) if g else 0 for g in m.groups())
        secs = d * 86400 + h * 3600 + mi * 60
        return float(secs) if secs > 0 else None
    m = re.search(r"resets?\s+(?:at\s+)?(\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}(?::\d{2})?(?:z|[+-]\d{2}:?\d{2})?)", t)
    if m:
        raw = m.group(1).upper().replace(" ", "T").replace("Z", "+00:00")
        try:
            when = _dt.datetime.fromisoformat(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=tz or _dt.timezone.utc)
            secs = when.timestamp() - now
            return secs if secs > 0 else None
        except ValueError:
            pass
    m = re.search(r"resets?\s+(?:on\s+)?([a-z]{3})[a-z]*\.?\s+(\d{1,2})"
                  r"(?:(?:,|\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm))?", t)
    if m and m.group(1) in _MONTHS:
        zone = tz or _dt.datetime.now().astimezone().tzinfo
        ref = _dt.datetime.fromtimestamp(now, zone)
        hour = int(m.group(3)) % 12 if m.group(3) else 0
        if m.group(5) == "pm":
            hour += 12
        minute = int(m.group(4)) if m.group(4) else 0
        try:
            when = ref.replace(month=_MONTHS[m.group(1)], day=int(m.group(2)),
                               hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return None
        if when.timestamp() <= now:
            when = when.replace(year=when.year + 1)
        return when.timestamp() - now
    return None


def stated_reset_from_context(error_context: Optional[Mapping[str, Any]],
                              now: float) -> Optional[float]:
    """``reset_at`` from ``extract_api_error_context`` -> seconds, or None."""
    if not isinstance(error_context, Mapping):
        return None
    raw = error_context.get("reset_at")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    secs = val - now if val > 1_000_000_000 else val
    return secs if secs > 0 else None


def lane_class(trigger_class: str, provider: Optional[str],
               text: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Apply the direct-pin rule: return ``(class, quota_window)``.

    On a direct pin (apx-N / bpx-N) the seat IS the provider, so a seat-level
    limit is ``quota_model`` with the stated window (7d for an identified
    weekly limit), never the 30-min ``quota_seat`` re-probe.
    """
    window = quota_window_from_text(text)
    if trigger_class == "quota_seat" and is_direct_pin(provider):
        return "quota_model", window
    return trigger_class, window


# x-relay-quota-window (claude-pool) -> the ceiling window it implies.
_RELAY_WINDOW_CEILING = {
    "five_hour": "5h", "5h": "5h",
    "seven_day": "7d", "7d": "7d",
    "seven_day_overage_included": "7d", "7d_oi": "7d",
    "seven_day_sonnet": "7d", "7d_sonnet": "7d",
}


def ceiling_window(window: Optional[str],
                   headers: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The window that clamps a stated reset: the text-derived one when known,
    else the relay's ``x-relay-quota-window`` (t_aa698edc).

    A relay ``quota_model`` for a model capped on every seat (Fable 7d_oi)
    carries a reset hours away in ``Retry-After`` while its text never says
    "weekly"; without the header window the 6 h ceiling cut the bench short
    and the harness re-probed the capped model every few hours."""
    if window:
        return window
    if not isinstance(headers, Mapping):
        return None
    raw = headers.get("x-relay-quota-window")
    return _RELAY_WINDOW_CEILING.get(str(raw or "").strip().lower())


# ── §4.1 cooldown math ────────────────────────────────────────────────────

def compute_cooldown_s(cls: str, n: int, *,
                       stated_reset_s: Optional[float] = None,
                       retry_after_s: Optional[float] = None,
                       window: Optional[str] = None,
                       jitter: float = 1.0) -> Optional[float]:
    """Per-class cooldown in seconds; None for classes that keep today's formula.

    ``until = now + (min(stated_reset, window_ceiling) if known else
    min(base_c * 2**n_c, ceiling_c)) * U(1.0, 1.1)``. A stated reset is used
    exactly (plus jitter), never doubled.
    """
    if cls not in COOLDOWN_TABLE:
        return None
    n = max(0, int(n))
    if cls == "quota_model" and stated_reset_s is not None and stated_reset_s > 0:
        ceiling = WINDOW_CEILING_7D_S if window == "7d" else WINDOW_CEILING_DEFAULT_S
        return min(float(stated_reset_s), ceiling) * jitter
    row = COOLDOWN_TABLE[cls]
    if cls == "pool_pressure":
        base = float(retry_after_s) if retry_after_s and retry_after_s > 0 else 2.0
    elif cls == "quota_seat":
        base = max(60.0, float(retry_after_s or 0.0))
    else:
        base = float(row.base_s or 0.0)
    return min(base * (2 ** n), row.ceiling_s) * jitter


def default_jitter(rng: Callable[[], float] = random.random) -> float:
    return 1.0 + 0.1 * rng()


def next_n(prev: Optional[StickyState], cls: str, now: float) -> int:
    """``n_c``: consecutive same-class failures within 1h of the previous restore."""
    if prev is None or prev.cls != cls:
        return 0
    if prev.active:
        return prev.n + 1
    if prev.returned_at is not None and now - prev.returned_at <= N_C_WINDOW_S:
        return prev.n + 1
    return 0


def should_arm(failing: Tuple[Any, Any], primary: Tuple[Any, Any]) -> bool:
    """Guard fix (pass-1 B1): arm/extend/escalate only when the FAILING
    (provider, model) equals the primary's. A 429 on the bpr Opus fallback
    after bpr Fable is not a primary failure."""
    f, p = _norm_pm(*failing), _norm_pm(*primary)
    return bool(p[0]) and f == p


def skips_quota_gate(cls: str) -> bool:
    return cls not in QUOTA_GATE_CLASSES


# t_d780729d: on a pooled relay lane the relay owns every seat's quota state. A
# quota class there is cached locally only until the relay's own stated reset
# (its Retry-After / reset_at), else for this short, fixed lifetime; it never
# doubles and never takes the 6 h -> 24 h open-ended default. After it the
# restore gate asks the relay (/eligibility) again.
RELAY_QUOTA_CACHE_S = 5 * MIN
RELAY_QUOTA_CLASSES = frozenset({"quota_seat", "quota_model"})
# The credential-pool failure reasons (FailoverReason values) that are seat
# quota on a relay lane, besides a bare 429: the relay owns them, the pool row
# stores nothing (credential_pool.relay_lane_quota_is_relays).
RELAY_QUOTA_FAILURE_REASONS = frozenset({"rate_limit", "upstream_rate_limit", "pool_exhausted"})


def _relay_pooled(provider: Optional[str]) -> bool:
    from agent.relay_lanes import is_relay_pooled

    return is_relay_pooled(provider)


def relay_quota_cooldown_s(cls: str, *, stated_reset_s: Optional[float] = None,
                           retry_after_s: Optional[float] = None,
                           window: Optional[str] = None, jitter: float = 1.0) -> float:
    """The relay's reset for this seat/model (times ``jitter``), else
    :data:`RELAY_QUOTA_CACHE_S`; the class ceiling applies after jitter."""
    reset = next((float(v) for v in (stated_reset_s, retry_after_s)
                  if isinstance(v, (int, float)) and v > 0), None)
    if reset is None:
        return RELAY_QUOTA_CACHE_S
    if window == "7d":
        ceiling = WINDOW_CEILING_7D_S
    elif cls == "quota_seat":
        ceiling = COOLDOWN_TABLE["quota_seat"].ceiling_s
    else:
        ceiling = WINDOW_CEILING_DEFAULT_S
    return min(reset * jitter, ceiling)


def skips_legacy_arm(cls: str, provider: Optional[str]) -> bool:
    """Whether the per-agent ``_rate_limited_until`` bench is skipped. Besides
    the class rule (:func:`skips_quota_gate`), a quota class on a pooled relay
    lane never arms it: that bench escalates to 4 h on this lane name alone,
    while the relay rotates the pool (t_d780729d)."""
    return skips_quota_gate(cls) or (cls in RELAY_QUOTA_CLASSES and _relay_pooled(provider))


def _load(store: StickyStore, key: StickyKey) -> Optional[StickyState]:
    try:
        return _store_mod.get(key, store)
    except StoreUnreadable:
        return None


def arm_sticky(store: StickyStore, key: StickyKey, *, cls: str, now: float,
               failing: Tuple[Any, Any], fallback: Tuple[Any, Any] = ("", ""),
               fallback_index: Optional[int] = None,
               stated_reset_s: Optional[float] = None,
               retry_after_s: Optional[float] = None,
               window: Optional[str] = None,
               jitter: Optional[float] = None,
               credit_code: Optional[str] = None) -> Optional[StickyState]:
    """The sticky writer (§4.2). Returns the new state, or None when it does
    not arm (non-sticky class, or the failing route is not the primary)."""
    if cls not in STICKY_CLASSES:
        return None
    if not should_arm(failing, (key.primary_provider, key.primary_model)):
        return None
    prev = _load(store, key)
    n = next_n(prev, cls, now)
    jit = default_jitter() if jitter is None else jitter
    if cls in RELAY_QUOTA_CLASSES and _relay_pooled(key.primary_provider):
        cooldown = relay_quota_cooldown_s(cls, stated_reset_s=stated_reset_s,
                                          retry_after_s=retry_after_s, window=window, jitter=jit)
    else:
        cooldown = compute_cooldown_s(cls, n, stated_reset_s=stated_reset_s,
                                      retry_after_s=retry_after_s, window=window, jitter=jit)
    state = dataclasses.replace(prev) if prev is not None else StickyState()
    was_active = bool(prev and prev.active)
    state.primary_provider, state.primary_model = key.primary_provider, key.primary_model
    fb_p, fb_m = _norm_pm(*fallback)
    if fb_p:
        state.fallback_provider, state.fallback_model = fb_p, fb_m
        state.fallback_index = fallback_index
    until = now + float(cooldown or 0.0)
    # §4.3 anti-loop: a fallback_failed return that fails again with the
    # same class disables fallback_failed until the re-armed until.
    if (prev is not None and not prev.active and prev.return_branch == "fallback_failed"
            and prev.cls == cls):
        state.ff_disabled_until = until
    state.cls = cls
    state.credit_code = credit_code
    state.n = n
    state.until_epoch = max(until, prev.until_epoch) if (was_active and prev) else until
    state.active = True
    state.last_failure_epoch = now
    if not was_active:
        state.entered_at = now
        state.turns_on_fallback = 0
        state.last_fallback_call_epoch = None
        state.last_fallback_session_id = None
    store.put(key, state, now)
    return state


ADVANCE_CLASSES = frozenset({"quota_model"})


def advance_sticky_fallback(store: StickyStore, key: StickyKey, *, cls: str, now: float,
                            failing: Tuple[Any, Any], fallback: Tuple[Any, Any],
                            fallback_index: Optional[int] = None) -> Optional[StickyState]:
    """Chain walk inside an active episode (t_fc121c8e): when the STORED
    fallback just refused with ``quota_model``, store the entry that activated
    so the next resume skips the exhausted one. Touches only the fallback
    fields; ``until``/``n``/``cls`` stay put (B1: a fallback failure never
    escalates the primary's clock). ``quota_seat`` is excluded: on a pool
    relay that is one seat the relay rotates around, not a dead entry."""
    if cls not in ADVANCE_CLASSES:
        return None
    state = _load(store, key)
    if state is None or not state.active:
        return None
    if _norm_pm(*failing) != _norm_pm(state.fallback_provider, state.fallback_model):
        return None
    fb_p, fb_m = _norm_pm(*fallback)
    if not fb_p:
        return None
    state.fallback_provider, state.fallback_model = fb_p, fb_m
    state.fallback_index = fallback_index
    store.put(key, state, now)
    return state


def note_fallback_success(store: StickyStore, key: StickyKey, now: float,
                          session_id: Optional[str],
                          route: Optional[Tuple[Any, Any]] = None) -> Optional[StickyState]:
    """Write-through of the fallback-side fields on every fallback success.

    ``route`` is the (provider, model) that served the call. Only a call on the
    STORED fallback warms it: ``last_fallback_call_epoch`` feeds the
    ``fallback_cold`` gate that keeps a rebuilt session on that fallback, and a
    chain-walk target serving calls (2026-11-01 00:16:50: alr/opus calls kept
    the dtlr/fable episode "warm", the rebuild resumed dtlr at 7% cache) says
    nothing about the stored fallback's cache."""
    state = _load(store, key)
    if state is None or not state.active:
        return state
    if route is not None and _norm_pm(*route) != _norm_pm(state.fallback_provider,
                                                          state.fallback_model):
        state.turns_on_fallback += 1
        store.put(key, state, now)
        return state
    state.last_fallback_call_epoch = now
    state.last_fallback_session_id = str(session_id or "") or None
    state.turns_on_fallback += 1
    store.put(key, state, now)
    return state


def note_compaction(store: StickyStore, key: StickyKey, now: float) -> Optional[StickyState]:
    """§4.3 ``compaction`` input: stamp ``last_compaction_epoch`` on the
    active episode. Called after every completed compaction, in place or
    rotating (in-place mode never rotates ``session_id``). No-op without an
    active episode."""
    state = _load(store, key)
    if state is None or not state.active:
        return state
    state.last_compaction_epoch = now
    store.put(key, state, now)
    return state


def seat_from_response(provider: Optional[str],
                       headers: Optional[Mapping[str, str]]) -> Optional[str]:
    """D6 seat: ``x-pool-served-by`` on a pooled response; the provider name
    (which carries N) on a direct pin; ``unknown``/missing -> None."""
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    served = (h.get("x-pool-served-by") or "").strip()
    if served and served.lower() != "unknown":
        return served
    if is_direct_pin(provider):
        return str(provider).strip().lower()
    return None


def note_primary_success(store: StickyStore, key: StickyKey, now: float, *,
                         provider: Optional[str],
                         headers: Optional[Mapping[str, str]] = None) -> StickyState:
    """Record ``last_primary_call_epoch`` / ``last_primary_seat`` (§4.3 State)
    and reset ``n_c`` after 30 min of restored primary service."""
    state = _load(store, key) or StickyState(primary_provider=key.primary_provider,
                                             primary_model=key.primary_model)
    state.last_primary_call_epoch = now
    seat = seat_from_response(provider, headers)
    if seat is not None:
        state.last_primary_seat = seat
    if (not state.active and state.returned_at is not None
            and now - state.returned_at >= N_C_RESET_AFTER_S):
        state.n = 0
    store.put(key, state, now)
    return state


def record_return(store: StickyStore, key: StickyKey, now: float,
                  branch: str) -> Optional[StickyState]:
    """ANY return: active=false, returned_at=now; until and n are kept."""
    state = _load(store, key)
    if state is None:
        return None
    state.active = False
    state.returned_at = now
    state.return_branch = branch
    store.put(key, state, now)
    return state


# ── /eligibility (Phase 1b relay endpoint) ────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Eligibility:
    bound_seat: Optional[str]
    bound_eligible: bool
    model_eligible: bool
    bound_expires_in_s: Optional[float]
    bound_idle_s: Optional[float]
    bound_expiry: Optional[str]
    snapshot_age_s: Optional[float]
    instance_id: str
    warm_eligible: bool = False
    warm_rank_effective: Optional[str] = None
    warm_seat: Optional[str] = None
    warm_age_s: Optional[float] = None
    warm_window_s: Optional[float] = None
    warm_refusal: Optional[str] = None
    # Free child slots on the bound / warm seat's box (claude-pool BoxCapacity,
    # t_90d3bd12). None = unknown, stale or an older relay: today's behaviour.
    bound_box_free: Optional[int] = None
    warm_box_free: Optional[int] = None
    # t_bbe0023c: warm holders the relay dropped for an active model cap
    # (``warm_skip: "model_capped"``). The relay only lists copies still inside
    # their window, so a non-empty list = "warm copy exists, not eligible".
    warm_skip: Optional[str] = None
    warm_skipped: Tuple[str, ...] = ()
    # t_d780729d: whether the answer carried ``model_eligible`` at all. A relay
    # build that omits the key reads as model_eligible=False; only an answer
    # that carries it may hold a session on its fallback (restore_allowed).
    model_eligible_known: bool = False


def _opt_int(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _opt_float(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def parse_eligibility(obj: Any) -> Optional[Eligibility]:
    """None (fail closed) on malformed, missing ``instance_id`` or stale > 300 s."""
    if not isinstance(obj, Mapping) or not obj.get("instance_id"):
        return None
    age = _opt_float(obj.get("snapshot_age_s"))
    if age is not None and age > ELIGIBILITY_STALE_S:
        return None
    seat = obj.get("bound_seat")
    return Eligibility(
        bound_seat=str(seat) if seat else None,
        bound_eligible=bool(obj.get("bound_eligible")),
        model_eligible=bool(obj.get("model_eligible")),
        model_eligible_known="model_eligible" in obj,
        bound_expires_in_s=_opt_float(obj.get("bound_expires_in_s")),
        bound_idle_s=_opt_float(obj.get("bound_idle_s")),
        bound_expiry=obj.get("bound_expiry"),
        snapshot_age_s=age,
        instance_id=str(obj.get("instance_id")),
        warm_eligible=bool(obj.get("warm_eligible")),
        warm_rank_effective=obj.get("warm_rank_effective"),
        warm_seat=str(obj.get("warm_seat")) if obj.get("warm_seat") else None,
        warm_age_s=_opt_float(obj.get("warm_age_s")),
        warm_window_s=_opt_float(obj.get("warm_window_s")),
        warm_refusal=obj.get("warm_refusal"),
        bound_box_free=_opt_int(obj.get("bound_box_free")),
        warm_box_free=_opt_int(obj.get("warm_box_free")),
        warm_skip=str(obj.get("warm_skip")) if obj.get("warm_skip") else None,
        warm_skipped=tuple(str(x) for x in (obj.get("warm_skipped") or ())
                           if x) if isinstance(obj.get("warm_skipped"), (list, tuple)) else (),
    )


def eligibility_url(base_url: str, *, model: str, session: Optional[str] = None,
                    user: Optional[str] = None) -> str:
    """scheme+host+port of the primary's base_url + ``/eligibility``. Pass the
    same affinity input the request carries: ``session=`` (apr header) or
    ``user=`` (bpr body)."""
    parts = urllib.parse.urlsplit(base_url)
    q: Dict[str, str] = {"model": model}
    if session:
        q["session"] = session
    if user:
        q["user"] = user
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/eligibility",
                                    urllib.parse.urlencode(q), ""))


def fetch_eligibility(base_url: str, *, model: str, session: Optional[str] = None,
                      user: Optional[str] = None,
                      timeout: float = ELIGIBILITY_TIMEOUT_S,
                      opener: Callable[..., Any] = urllib.request.urlopen) -> Optional[Eligibility]:  # lane-door: ok -- no key
    """One GET, 500 ms timeout. Unreachable / error -> None (fail closed)."""
    try:
        with opener(eligibility_url(base_url, model=model, session=session, user=user),
                    timeout=timeout) as resp:
            return parse_eligibility(json.loads(resp.read().decode("utf-8")))
    except Exception as exc:  # noqa: BLE001
        logger.debug("eligibility probe failed: %s", exc)
        return None


class TurnEligibility:
    """At most one ``/eligibility`` call per turn, cached for that turn."""

    def __init__(self, fetch: Callable[[], Optional[Eligibility]]) -> None:
        self._fetch = fetch
        self._turn: Any = object()
        self._value: Optional[Eligibility] = None
        self.calls = 0

    def get(self, turn_id: Any) -> Optional[Eligibility]:
        if turn_id != self._turn:
            self._turn = turn_id
            self.calls += 1
            self._value = self._fetch()
        return self._value


# ── §4.3 the single return gate ───────────────────────────────────────────

class Decision(NamedTuple):
    allowed: bool
    branch: Optional[str]
    reason: str
    gate_bound_expires_in_s: Optional[float] = None
    warm: Optional[Dict[str, Any]] = None   # warm-seat §4.4 poll snapshot (ledger rows)


EligibilityFn = Callable[[], Optional[Eligibility]]
BenchFn = Callable[[], bool]


def _warm_seat(state: StickyState, now: float, *, primary_provider: str,
               eligibility: Optional[EligibilityFn],
               direct_pin_benched: Optional[BenchFn]) -> Tuple[bool, str, Optional[float]]:
    lpc = state.last_primary_call_epoch
    if lpc is None or now - lpc >= WARM_SEAT_MAX_AGE_S:
        return False, "warm_seat: last primary call >= 55 min (or never)", None
    if is_direct_pin(primary_provider):
        benched = bool(direct_pin_benched()) if direct_pin_benched else False
        if benched:
            return False, "warm_seat: direct pin benched (sticky/auth/quota)", None
        return True, "warm_seat: direct pin, age < 55 min, not benched", None
    elig = eligibility() if eligibility else None
    if elig is None:
        return False, "warm_seat: /eligibility unreachable or stale", None
    exp = elig.bound_expires_in_s
    seat = state.last_primary_seat
    seat_ok = bool(seat) and seat != "unknown" and elig.bound_seat == seat
    # bound_expires_in_s is null when the relay's AffinityMap has no time
    # expiry (bound_expiry="none", claude-pool since t_4bbac8a8): a binding
    # that still reports bound_seat == last_primary_seat is live.
    ttl_ok = exp is None or exp >= BOUND_EXPIRES_MIN_S
    if elig.bound_box_free == 0:
        # Ace 09-27 04:38: return to the warm seat "unless that box is too
        # full and contended". Stay sticky; the next boundary re-checks.
        return False, BOX_FULL_REASON, exp
    if seat_ok and elig.bound_eligible and ttl_ok:
        return True, f"warm_seat: bound seat {seat} eligible", exp
    why = []
    if not seat_ok:
        why.append(f"bound_seat {elig.bound_seat!r} != last_primary_seat {seat!r}")
    if not elig.bound_eligible:
        why.append("bound seat not eligible")
    if not ttl_ok:
        why.append(f"bound_expires_in_s {exp} < 60")
    return False, "warm_seat: " + "; ".join(why), exp


BOX_FULL_REASON = "warm_seat: bound box full"
RELAY_MODEL_INELIGIBLE_REASON = "relay: no seat eligible for the model"


def _box_full(elig: Optional[Eligibility], verdict: Optional[str]) -> bool:
    """A warm return would land on a box with no free child slot: the bound
    box, or (``return_now``: the relay's warm pick routes there) the warm
    seat's box. Unknown (None) never refuses."""
    if elig is None:
        return False
    return elig.bound_box_free == 0 or (verdict == "return_now" and elig.warm_box_free == 0)


def _box_fields(elig: Eligibility) -> Dict[str, Any]:
    return {"bound_box_free": elig.bound_box_free, "warm_box_free": elig.warm_box_free}


def warm_refusal_arm(session_key: Optional[str], pct: Any = WARM_REFUSAL_AB_PCT_DEFAULT) -> bool:
    """Warm-seat spec §5 P3 A/B: sha1(session_key) % 100 < pct -> refusal arm
    (the relay's ``warm_ab_enforce_arm`` hash, harness-side knob)."""
    if not session_key:
        return False
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return False
    return int(hashlib.sha1(session_key.encode("utf-8")).hexdigest(), 16) % 100 < pct


def _warm_snapshot(elig: Eligibility, arm: bool, verdict: Optional[str]) -> Dict[str, Any]:
    return {"warm_rank_effective": elig.warm_rank_effective, "warm_refusal": elig.warm_refusal,
            "warm_seat": elig.warm_seat, "warm_age_s": elig.warm_age_s,
            "warm_window_s": elig.warm_window_s, "warm_eligible": elig.warm_eligible,
            "warm_refusal_arm": arm, "warm_gate": verdict, **_box_fields(elig)}


def warm_gate(elig: Optional[Eligibility], *, refusal_arm: bool) -> Optional[str]:
    """Warm-seat spec §4.4 verdict at a restore boundary, keyed only on
    ``warm_rank_effective`` and ``warm_refusal``:

    * ``"return_now"`` - enforce, ``warm_eligible`` and age < window;
    * ``"refuse"``     - refusal half (shadow|enforce, ``warm_refusal`` on,
      session in the A/B arm): a warm copy exists but no warm seat is eligible.
      A copy the relay dropped for a model cap (``warm_skipped``) counts as
      "warm copy exists, not eligible" (t_e001a935, fallback spec D6);
    * ``"cap"``        - refusal half, but the primary's warm copy has expired
      or has no entry. Telemetry only: :func:`restore_allowed` no longer
      returns early on it (Ace 2026-09-25 19:35 "do not bother returning
      early"; D6 rejects the warm-seat spec P3 hard cap, Apollo t_e001a935);
    * ``None``         - the fallback spec rule unchanged (relay unreachable, no
      warm fields, ``off``, ``warm_refusal=off``, control arm, or shadow with a
      warm eligible seat).
    """
    if elig is None:
        return None
    mode = elig.warm_rank_effective
    if mode not in ("shadow", "enforce"):
        return None
    age, win = elig.warm_age_s, elig.warm_window_s
    has_copy = ((age is not None and win is not None and age < win)
                or (elig.warm_skip is not None and bool(elig.warm_skipped)))
    if mode == "enforce" and elig.warm_eligible and has_copy:
        return "return_now"
    if elig.warm_refusal == "off" or not refusal_arm:
        return None
    if not has_copy:
        return "cap"
    return None if elig.warm_eligible else "refuse"


def _compacted_since_fallback(state: StickyState, live_session_id: Optional[str]) -> bool:
    """§4.3 compaction input: an in-place compaction marker newer than the last
    fallback call, or a session_id rotated since it (rotating compaction)."""
    last_fb = state.last_fallback_call_epoch
    if last_fb is None:
        last_fb = state.entered_at
    lc = state.last_compaction_epoch
    if lc is not None and last_fb is not None and lc > last_fb:
        return True
    return bool(live_session_id and state.last_fallback_session_id
                and live_session_id != state.last_fallback_session_id)


def restore_allowed(state: Optional[StickyState], now: float, *, probe: bool = False,
                    live_session_id: Optional[str] = None,
                    primary_provider: str = "",
                    primary_endpoint: Optional[str] = None,
                    eligibility: Optional[EligibilityFn] = None,
                    direct_pin_benched: Optional[BenchFn] = None,
                    sticky_policy: bool = True,
                    refusal_arm: bool = False) -> Decision:
    """§4.3: return iff (now >= until AND (warm_seat|fallback_cold|compaction)).

    ``probe=False`` is the cheap form (no network I/O): until, active,
    fallback_cold, compaction. ``probe=True`` adds warm_seat and the warm-seat
    spec §4.4 gate (:func:`warm_gate`; relay primaries only). The mid-turn
    ``fallback_failed`` branch is :func:`fallback_failed_allowed` and never
    consults the warm gate (a failing fallback is never stranded).
    """
    if not sticky_policy or state is None or not state.active:
        return Decision(True, None, "no active sticky state")
    if now < state.until_epoch:
        return Decision(False, None, f"until: {state.until_epoch - now:.0f}s remaining")
    if (state.cls in UNSEATED_RETURN_CLASSES
            and not has_seat_signal(primary_provider or state.primary_provider)):
        # No warm_seat signal can ever exist for this primary (not a relay,
        # not a direct pin), so without this branch an active user is held on
        # the fallback until it idles 60 min (t_b2e9bb23, measured 90 min).
        return Decision(True, TRANSIENT_BRANCH,
                        f"transient cause ({state.cls}); cooldown elapsed, "
                        "primary has no seat signal")
    _pin = primary_provider or state.primary_provider
    if state.cls in PIN_COOLDOWN_CLASSES and is_relay_pinned(_pin):
        if not has_seat_signal(_pin) or (state.cls == "pool_pressure"
                                         and capacity_pin_on_relay(_pin, primary_endpoint)):
            return Decision(True, PIN_COOLDOWN_BRANCH,
                            f"pinned seat refused ({state.cls}); cooldown elapsed")
    if state.cls in CREDIT_COOLDOWN_CLASSES and state.credit_code:
        return Decision(True, CREDIT_COOLDOWN_BRANCH,
                        f"credit lane ({state.cls}); cooldown elapsed, "
                        "primary has no seat signal")
    if state.cls in DUET_COOLDOWN_CLASSES:
        from agent.duet_receipt import is_duet_provider

        if is_duet_provider(_pin):
            return Decision(True, DUET_COOLDOWN_BRANCH,
                            f"claude-duet refusal ({state.cls}); cooldown elapsed, "
                            "primary has no seat signal")
    reasons: List[str] = []
    exp: Optional[float] = None
    verdict: Optional[str] = None
    warm: Optional[Dict[str, Any]] = None
    box_full = False
    # A compaction since the last fallback call rewrote the conversation, so the
    # primary seat's cached copy no longer matches what will be sent: a return now
    # is cold whatever /eligibility says about the seat. `compaction` therefore
    # outranks `warm_seat` (t_2b064101 rig, 2026-09-27: branch=warm_seat with
    # cache_read 2449/8399 on the return call). The probe still runs below so the
    # ledger keeps the warm/box snapshot.
    compacted = _compacted_since_fallback(state, live_session_id)
    if probe:
        provider = primary_provider or state.primary_provider
        if eligibility is not None:
            _once: List[Optional[Eligibility]] = []
            _fetch = eligibility

            def eligibility() -> Optional[Eligibility]:  # one poll per gate call
                if not _once:
                    _once.append(_fetch())
                return _once[0]

        if eligibility is not None and not is_direct_pin(provider):
            elig = eligibility()
            verdict = warm_gate(elig, refusal_arm=refusal_arm)
            if elig is not None and elig.warm_rank_effective in ("shadow", "enforce"):
                warm = _warm_snapshot(elig, refusal_arm, verdict)
            if _box_full(elig, verdict):
                box_full = True
                warm = {**(warm or {}), **_box_fields(elig)}
            if verdict == "return_now" and not box_full and not compacted:
                return Decision(True, "warm_seat",
                                f"warm_seat: warm eligible seat {elig.warm_seat} "
                                f"(warm_rank=enforce, age {elig.warm_age_s}s < {elig.warm_window_s}s)",
                                elig.bound_expires_in_s, warm)
        if box_full:
            reasons.append(BOX_FULL_REASON)
            exp = elig.bound_expires_in_s
        elif verdict != "refuse" and not compacted:
            ok, why, exp = _warm_seat(state, now, primary_provider=provider,
                                      eligibility=eligibility, direct_pin_benched=direct_pin_benched)
            if ok:
                return Decision(True, "warm_seat", why, exp, warm)
            reasons.append(why)
        # verdict == "cap" (primary warm copy expired/absent) does NOT return
        # here: the fallback copy may still be warm, and D6 waits for
        # fallback_cold/compaction below (t_e001a935; no cap_expiry branch).
        if ((state.cls in RELAY_QUOTA_CLASSES or state.cls == NO_FIRST_BYTE_BUDGET_CLASS)
                and _relay_pooled(provider)
                and eligibility is not None and not is_direct_pin(provider)):
            # t_d780729d: the episode's quota verdict was only a short local cache;
            # past it the relay's answer for this model decides. A relay that says
            # no seat can serve the model keeps the session on its fallback (the
            # cold/compaction branches below would only replay the refusal).
            # A budget cut counts too (2026-11-13: a 600 s cut on claude-dtlr/Fable
            # with 23/25 seats drained returned to Fable next turn and looped).
            # This reads the session-scoped /eligibility answer on any relay URL; the
            # loopback-only capacity probe is a separate gate (fallback_wiring.
            # _primary_capacity_hold) and is not folded into this answer.
            # Unreachable / stale -> None -> the branches below, unchanged; so is an
            # answer without a ``model_eligible`` key (an older relay build).
            elig = eligibility()
            if (elig is not None and elig.model_eligible_known
                    and not (elig.model_eligible or elig.bound_eligible)):
                return Decision(False, None, RELAY_MODEL_INELIGIBLE_REASON, exp, warm)
    last_fb = state.last_fallback_call_epoch
    if last_fb is None:
        last_fb = state.entered_at
    if last_fb is not None and now - last_fb > FALLBACK_COLD_S:
        return Decision(True, "fallback_cold", f"fallback idle {now - last_fb:.0f}s", exp, warm)
    reasons.append("fallback_cold: last fallback call <= 60 min ago")
    lc = state.last_compaction_epoch
    if lc is not None and last_fb is not None and lc > last_fb:
        return Decision(True, "compaction", "compaction ran since last fallback call", exp, warm)
    if (live_session_id and state.last_fallback_session_id
            and live_session_id != state.last_fallback_session_id):
        return Decision(True, "compaction", "session_id rotated since last fallback call", exp, warm)
    reasons.append("compaction: none since last fallback call")
    if verdict == "refuse":
        return Decision(False, None, "no_warm_primary_seat", exp, warm)
    if box_full:
        return Decision(False, None, BOX_FULL_REASON, exp, warm)
    return Decision(False, None, " | ".join(reasons), exp, warm)


def fallback_failed_allowed(state: Optional[StickyState], failed_class: str, now: float, *,
                            primary_provider: str = "",
                            eligibility: Optional[EligibilityFn] = None,
                            direct_pin_benched: Optional[BenchFn] = None,
                            sticky_policy: bool = True) -> Decision:
    """§4.3 ``fallback_failed``: the FALLBACK just failed with a quota class
    and the primary is eligible -> return instead of walking the chain.
    Ignores ``until``; blocked by ``ff_disabled_until`` (anti-loop)."""
    if not sticky_policy or state is None or not state.active:
        return Decision(False, None, "fallback_failed: no active sticky state")
    if failed_class not in FALLBACK_FAILED_CLASSES:
        return Decision(False, None, f"fallback_failed: class {failed_class} is not a quota class")
    if now < (state.ff_disabled_until or 0.0):
        return Decision(False, None, "fallback_failed: disabled (anti-loop) until re-armed until")
    provider = primary_provider or state.primary_provider
    if is_direct_pin(provider):
        if direct_pin_benched and direct_pin_benched():
            return Decision(False, None, "fallback_failed: direct-pin primary benched")
        return Decision(True, "fallback_failed", "direct-pin primary not benched")
    elig = eligibility() if eligibility else None
    if elig is None:
        return Decision(False, None, "fallback_failed: /eligibility unreachable or stale")
    if not (elig.model_eligible or elig.bound_eligible):
        return Decision(False, None, "fallback_failed: primary not eligible")
    return Decision(True, "fallback_failed", "primary eligible", elig.bound_expires_in_s)


def direct_pin_benched(store: StickyStore, key: StickyKey, now: float, *,
                       token_fp: Optional[str] = None,
                       registry_exhausted: Optional[BenchFn] = None) -> bool:
    """Direct-pin eligibility: an active sticky, an auth mark or a quota bench."""
    state = _load(store, key)
    if state is not None and state.active and now < state.until_epoch:
        return True
    if token_fp and store.auth_marked(token_fp, now):
        return True
    return bool(registry_exhausted and registry_exhausted())


# ── §4.2 rebuild decision + resume target ─────────────────────────────────

class RebuildDecision(NamedTuple):
    action: str            # primary | resume | return | store_unreadable
    state: Optional[StickyState]
    decision: Optional[Decision]


def decide_rebuild(store: StickyStore, key: StickyKey, now: float, *,
                   live_session_id: Optional[str],
                   primary_endpoint: Optional[str] = None,
                   capacity_hold: Optional[Callable[[], Optional[str]]] = None,
                   eligibility: Optional[EligibilityFn] = None,
                   direct_pin_benched: Optional[BenchFn] = None,
                   sticky_policy: bool = True,
                   refusal_arm: bool = False) -> RebuildDecision:
    """The single construction-time decision (gateway pre-run site)."""
    if not sticky_policy:
        return RebuildDecision("primary", None, None)
    try:
        state = _store_mod.get(key, store)
    except StoreUnreadable:
        logger.warning("sticky store unreadable at rebuild; starting on primary "
                       "(lineage root %s)", key.lineage_root)
        return RebuildDecision("store_unreadable", None, None)
    if state is None or not state.active:
        return RebuildDecision("primary", state, None)
    held = capacity_hold() if capacity_hold is not None else None
    if held:
        # 2026-11-13: the primary's relay states it cannot serve the primary model;
        # a rebuilt session resumes its fallback whatever the episode's class.
        return RebuildDecision("resume", state, Decision(False, None, held))
    if state.cls in TRANSIENT_CLASSES:
        # A restart never resumes a transient episode, even inside its
        # cooldown: the rebuilt session starts on the primary and the normal
        # per-turn failover decides again.
        d = Decision(True, TRANSIENT_BRANCH,
                     f"transient cause ({state.cls}); restart resumes on primary")
        return RebuildDecision("return", record_return(store, key, now, TRANSIENT_BRANCH), d)
    d = restore_allowed(state, now, probe=True, live_session_id=live_session_id,
                        primary_provider=key.primary_provider,
                        primary_endpoint=primary_endpoint, eligibility=eligibility,
                        direct_pin_benched=direct_pin_benched, refusal_arm=refusal_arm)
    if d.allowed:
        return RebuildDecision("return", record_return(store, key, now, d.branch or ""), d)
    return RebuildDecision("resume", state, d)


def resume_target_index(chain: Sequence[Mapping[str, Any]],
                        state: StickyState) -> Tuple[int, bool]:
    """Chain index of the stored fallback entry; ``(0, True)`` when it is no
    longer in the chain (config reload -> walk from the head, recorded)."""
    want = _norm_pm(state.fallback_provider, state.fallback_model)
    for i, fb in enumerate(chain or ()):
        if _norm_pm(fb.get("provider"), fb.get("model")) == want:
            return i, False
    return 0, True


def token_fingerprint(bearer: Optional[str]) -> str:
    import hashlib

    return hashlib.sha256(str(bearer or "").encode("utf-8")).hexdigest()[:12] if bearer else ""


# ── §4.8 notice riders ────────────────────────────────────────────────────

HOPS = ("client→relay", "relay", "relay→bridge", "bridge→anthropic",
        "client→proxy", "proxy→anthropic", "client→bridge",
        "client→cli", "cli→anthropic",
        # Our DPX content-alias layer, between the bridge and Anthropic (t_40a9186f).
        "bridge→dpx")
# Genuinely unknown fields (pooled lane, no relay attribution). Rendered as
# words, never a bare "?" (t_246ce7d6: "hop ? on sub ?" was unreadable).
HOP_UNKNOWN = "hop unknown"
SUB_UNKNOWN = "sub unknown"
_RELAY_HOP_ASCII = {"relay": "relay", "relay->bridge": "relay→bridge",
                    "bridge->upstream": "bridge→anthropic"}


def normalize_hop(raw: Optional[str]) -> Optional[str]:
    """Relay ``x-relay-error-hop`` ASCII values -> the notice enum."""
    if not raw:
        return None
    raw = str(raw).strip()
    if raw in HOPS:
        return raw
    return _RELAY_HOP_ASCII.get(raw.lower())


# claude-pool deploy-drain 503 (t_4349cf26): decided AT the relay, no seat.
RELAY_DRAIN_CAUSE = "relay draining for deploy"
# Anthropic 400 "Third-party apps now draw from your extra usage" (t_7f2ced0d).
THIRD_PARTY_CAUSE = "plan billing refused (extra usage only)"
# Anthropic 400 "You're out of extra usage" (t_f00f05bd).
EXTRA_USAGE_EXHAUSTED_CAUSE = "extra usage exhausted"
# Bridge 409 tui_history_diverged (t_693aa2e5): the bridge demoted this
# conversation's interactive session; its reason follows in parentheses.
SESSION_DEMOTED_CAUSE = "interactive session demoted"
_DEMOTE_REASON_RE = re.compile(r"has been demoted \(([^)]+)")


def _session_demoted_cause(t: str) -> str:
    m = _DEMOTE_REASON_RE.search(t)
    reason = m.group(1).strip() if m else ""
    return f"{SESSION_DEMOTED_CAUSE} ({reason})" if reason else SESSION_DEMOTED_CAUSE


# §4.8 renderer floors (t_a716610d): the branches that render when the harness
# did NOT classify the failure. Each one is a dead-letter detection point
# (``fallback_events.note_unclassified``); the rendered text stays as is.
UNCLASSIFIED_CAUSE = "unclassified error"
FLOOR_CAUSE = "unclassified_cause"
FLOOR_HOP_SUB = "hop_sub_unknown"
FLOOR_HEAD = "generic_head"
_HOP_SUB_UNKNOWN_SEG = f"({HOP_UNKNOWN}, {SUB_UNKNOWN})"


# Relay 504s that arrive BEFORE the first byte (t_6eddafcd): the relay buffers
# the whole upstream body, so "upstream attempt timed out" means the seat
# never answered within the relay's per-attempt budget. Not a client read
# timeout and not a mid-stream stall.
SEAT_TIMEOUT_RELAY_ERROR = "upstream attempt timed out"
SEAT_TIMEOUT_CAUSE = "seat timed out"
RELAY_DEADLINE_CAUSE = "relay deadline exceeded"
POOL_NO_OTHER_SEAT = "pool had no other seat"
_CLIENT_READ_TIMEOUT_EXC = frozenset(("ReadTimeout", "APITimeoutError"))


def _elapsed_text(seconds: Any) -> Optional[str]:
    """``7m00s`` / ``42s`` for a positive duration, else None."""
    try:
        s = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    if s <= 0:
        return None
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def _seat_timeout_body(row: Mapping[str, Any], seat: str) -> str:
    """``sub-vps-18 did not answer in 7m00s (relay deadline)``."""
    who = "the seat" if seat == SUB_UNKNOWN else seat
    took = _elapsed_text(row.get("elapsed_s"))
    if took:
        return f"{who} did not answer in {took} (relay deadline)"
    return f"{who} did not answer before the relay deadline"


def _pool_context(row: Mapping[str, Any]) -> str:
    """`` · pool had no other seat`` when the relay stated zero eligible seats
    besides the failing one (``x-pool-other-eligible: 0`` / v2
    ``x-relay-eligible: 0``): the failure was lane-wide, not one seat."""
    return f" · {POOL_NO_OTHER_SEAT}" if row.get("pool_eligible") == 0 else ""


# claude-pool box-level refusals (t_0ff05041): no session slot / CLI-child cap
# on the relay box, and an interactive session that missed its startup deadline.
BOX_CAPACITY_CAUSE = "relay box at session capacity"
BOX_STARTUP_CAUSE = "relay session startup timed out"

# Our bridge/relay refused the request SHAPE for the lane (t_1ed37625). The
# banner names OUR hop as the source: these codes are never Anthropic's.
LANE_INCAPABLE_CAUSE = "this route cannot serve this request shape"
LANE_INCAPABLE_NOT_ANTHROPIC = "ours, not Anthropic"

# The lane door's own 503 (``relay_error_hop: front``, t_ee435256): no relay behind the door.
# The causes the door sends when its upstreams are down, and the planned standby drill (the
# string is the contract with the claude-pool drill marker, t_58aa175e).
DOOR_DOWN_CAUSES = frozenset({"local_unavailable", "studio_unavailable", "upstream_unavailable",
                              "studio-failover"})
DOOR_DRILL_CAUSE = "standby_drill"
DOOR_DOWN_HEAD = FAILOVER_PHRASES[FailoverReason.relay_door_down]
DOOR_DRILL_HEAD = "standby drill"


def door_head(row: Mapping[str, Any]) -> Optional[str]:
    """``our own servers were not answering`` / ``standby drill`` for a lane-door (hop front) row, else None."""
    cause = row.get("door_cause")
    if not isinstance(cause, str):
        return None
    return DOOR_DRILL_HEAD if cause.strip().lower() == DOOR_DRILL_CAUSE else DOOR_DOWN_HEAD


def door_rider(row: Mapping[str, Any]) -> str:
    """``503 local unavailable (ours, not Anthropic)``; the
    drill and any other stated cause (verbatim, bounded) in their own words."""
    from agent.fallback_cause import _bounded

    cause = str(row.get("door_cause") or "").strip()
    if cause.lower() == DOOR_DRILL_CAUSE:
        return f"planned standby drill, relays stopped on purpose ({LANE_INCAPABLE_NOT_ANTHROPIC})"
    st = row.get("http_status") or 503
    if cause.lower() in DOOR_DOWN_CAUSES:
        cause = cause.replace("_", " ").replace("-", " ")
        return f"{st} {cause} ({LANE_INCAPABLE_NOT_ANTHROPIC})"
    said = f'"{_bounded(cause, 60)}"' if cause else "no cause given"
    return f"{st} {said} ({LANE_INCAPABLE_NOT_ANTHROPIC})"


# t_d41de21a: the relay refused a per-seat pin (``pinned sub unavailable: <why>``). The head says
# the pinned seat is unavailable; the tail says why, in words, never naming the seat, the lane or a
# card (the header already names the route; owner ruling 2026-10-17). A reason not listed here is
# shown only when it is a plain token (operator 2026-12-05: a string the relay invents later could
# carry a seat or card), underscores read as spaces; anything else gets no tail.
PIN_REFUSED_HEAD = FAILOVER_PHRASES[FailoverReason.pin_refused]
_PIN_REFUSAL_PLAIN_TOKEN = re.compile(r"[a-z_]{1,24}")


def pin_refusal_head(row: Mapping[str, Any]) -> Optional[str]:
    """``pinned seat unavailable`` for a row the relay refused as a pinned seat, else None."""
    return PIN_REFUSED_HEAD if isinstance(row.get("pin_refusal"), str) else None


LOCAL_REFUSAL_HEAD = "refused locally"


def local_refusal_head(row: Mapping[str, Any]) -> Optional[str]:
    """``refused locally`` for a request the harness refused before sending
    (fallback_events.local_refusal, t_14b87c5d), else None."""
    return LOCAL_REFUSAL_HEAD if isinstance(row.get("local_refusal"), str) else None


def local_refusal_rider(row: Mapping[str, Any]) -> str:
    """``<provider>: request refused locally before sending: <first sentence>``.
    The exception's own ``<provider>: `` prefix is dropped, never repeated."""
    provider = str(row.get("from_provider") or "the provider")
    said = str(row.get("local_refusal") or "").strip()
    if said.startswith(f"{provider}: "):
        said = said[len(provider) + 2:]
    head = f"{provider}: request refused locally before sending"
    return f"{head}: {said}" if said else head


def pin_refusal_rider(row: Mapping[str, Any]) -> str:
    """``pinned seat is set aside for maintenance`` / ...; a plain-token reason without a phrase as
    ``pinned seat unavailable: <word>``; anything else ``pinned seat unavailable``."""
    phrase = refusal_phrase(row)
    if phrase:
        return phrase
    why = str(row.get("pin_refusal") or "").strip()
    if _PIN_REFUSAL_PLAIN_TOKEN.fullmatch(why):
        return f"{PIN_REFUSED_HEAD}: {why.replace('_', ' ')}"
    return PIN_REFUSED_HEAD


def _lane_incapable_cause(row: Mapping[str, Any]) -> str:
    """``this route cannot serve tools`` / ``... images`` from the body's machine code
    (``row["lane_code"]``); the generic shape wording without one."""
    from agent.fallback_capability import LANE_INCAPABLE_CODES

    code = str(row.get("lane_code") or "").strip().lower()
    if code == "mode_not_allowed":
        return "lane closed to this delivery mode"
    if code == "contentalias:history_tool":
        return "lane cannot alias this transcript's tool history"
    shape = LANE_INCAPABLE_CODES.get(code) if code else None
    return f"this route cannot serve {shape}" if shape else LANE_INCAPABLE_CAUSE


def _lane_incapable_body(row: Mapping[str, Any], seat: str) -> str:
    """``this route cannot serve tools — 400 tui_tools_unsupported at the bridge (ours,
    not Anthropic) on sub-vps-24``. The relay's own ``mode_not_allowed`` is
    ``at the relay``; a bridge ``tui_*`` code is ``at the bridge``."""
    code = str(row.get("lane_code") or "").strip().lower()
    st = row.get("http_status") or "error"
    if not code:
        # No machine code on the row: the hop is whatever the relay stated (or
        # unknown), rendered by the shared segment like every other class.
        return f"{_lane_incapable_cause(row)} {_hop_segment(normalize_hop(row.get('hop')), seat, st)}"
    from agent.fallback_capability import bridge_code_where

    where = bridge_code_where(code)
    seat_seg = f" on {seat}" if seat != SUB_UNKNOWN else f" ({SUB_UNKNOWN})"
    return (f"{_lane_incapable_cause(row)} — {st} {code} {where} "
            f"({LANE_INCAPABLE_NOT_ANTHROPIC}){seat_seg}")


def invalid_response_cause(row: Mapping[str, Any]) -> str:
    """``empty response (stop_reason=tool_use, 0 content blocks, 462 out)``
    from a rejected billed response's floor evidence (t_d35beb85)."""
    fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
    blocks = fl.get("content_blocks")
    parts = []
    if fl.get("stop_reason"):
        parts.append(f"stop_reason={fl['stop_reason']}")
    if isinstance(blocks, int):
        parts.append(f"{blocks} content block{'' if blocks == 1 else 's'}")
    if isinstance(fl.get("output_tokens"), int):
        parts.append(f"{fl['output_tokens']} out")
    if not parts and fl.get("detail"):
        parts.append(str(fl["detail"])[:80])
    head = "empty response" if blocks == 0 else "invalid response"
    return f"{head} ({', '.join(parts)})" if parts else head


def _prompt_size(tokens: Any) -> str:
    """`` prompt 321k tok`` for a known billed prompt size, else ``""``."""
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        return ""
    return f" prompt {round(tokens / 1000)}k tok" if tokens >= 1000 else f" prompt {tokens} tok"


RELAY_EMPTY_CHAIN_MAX = 240
_RUNG_NAMES = {"none": "as-is", "drop_fgts": "−fgts beta", "perturb_prompt": "+\\n prompt"}
_ROTATE_RUNGS = {"rotate": "", "drop_fgts+rotate": " −fgts", "perturb_prompt+rotate": " +\\n prompt"}


def _empty_reply_head(fl: Mapping[str, Any]) -> str:
    """``empty tool-call reply`` for a stop_reason=tool_use empty, else ``empty reply``."""
    return "empty tool-call reply" if fl.get("stop_reason") == "tool_use" else "empty reply"


def _empty_shape(fl: Mapping[str, Any]) -> str:
    """`` (stop_reason=tool_use, 0 content blocks, ~240 out)`` from the floor."""
    parts = []
    if fl.get("stop_reason"):
        parts.append(f"stop_reason={fl['stop_reason']}")
    blocks = fl.get("content_blocks")
    if isinstance(blocks, int):
        parts.append(f"{blocks} content block{'' if blocks == 1 else 's'}")
    out = fl.get("output_tokens")
    if isinstance(out, int) and not isinstance(out, bool):
        parts.append(f"~{int(round(out, -1))} out")
    return f" ({', '.join(parts)})" if parts else ""


def _rung(kind: str, seat: Optional[str], prev: Optional[str], seat_names: bool) -> str:
    """One ladder rung: ``as-is`` / ``−fgts beta`` / ``rotate→sub-vps-9 −fgts``;
    an unknown kind prints verbatim."""
    if kind in _ROTATE_RUNGS or (seat and prev and seat != prev):
        tail = _ROTATE_RUNGS.get(kind, f" {_RUNG_NAMES.get(kind, kind)}")
        to = (seat if seat_names else "a sub") if seat else "?"
        return f"rotate→{to}{tail}"
    return _RUNG_NAMES.get(kind, kind)


def _relay_empty_chain(row: Mapping[str, Any], seat_names: bool) -> Optional[str]:
    """``empty tool-call reply ×3 from sub-vps-22 (stop_reason=tool_use, 0
    content blocks, ~240 out): as-is, −fgts beta, rotate→sub-vps-9 −fgts; req_…;
    prompt 203k tok — relay ladder exhausted, falling to next lane`` when the
    pooled relay already ran its own empty-content ladder
    (``x-pool-empty-content-retried: gave_up``, claude-pool #193) and gave up.
    The relay seat is the subject, never "from Anthropic" (t_9783560a).
    None otherwise (t_6eddafcd)."""
    fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
    if fl.get("relay_retry") != "gave_up":
        return None
    seats = [str(x) for x in (fl.get("relay_attempts") or ()) if x]
    rungs = [str(x) for x in (fl.get("relay_perturbations") or ()) if x]
    rids = [str(x) for x in (fl.get("relay_request_ids") or ()) if x]
    prompt = _prompt_size(fl.get("prompt_tokens"))
    head = _empty_reply_head(fl)
    shape = _empty_shape(fl)

    def name(seat: str) -> str:
        return seat if seat_names else "a sub"

    if not seats:
        seat = row.get("seat") or fl.get("served_by")
        where = f" from {name(str(seat))}" if seat and seat != "unknown" else ""
        return f"{head}{where}{shape} — relay retried, gave up"
    lead = f"{head} ×{len(seats)} from {name(seats[0])}{shape}"
    if rungs:
        steps, prev = [], None
        for i, kind in enumerate(rungs):
            seat = seats[i] if i < len(seats) else None
            steps.append(_rung(kind, seat, prev, seat_names))
            prev = seat or prev
        lead += ": " + ", ".join(steps)
        tail = " — relay ladder exhausted, falling to next lane"
    else:
        distinct = list(dict.fromkeys(seats))
        tail = (f" — relay retried same seat ×{len(seats)}, gave up" if len(distinct) == 1
                else f" — relay retried ×{len(seats)} across "
                     f"{', '.join(name(s) for s in distinct)}, gave up")
    # t_c706fd1e: one short id per billed attempt, greppable in the relay log
    # and the subs ledger (upstream_request_id). Dropped first when too long.
    ids = "; " + ", ".join(f"req_…{r[-6:]}" for r in rids) if rids else ""
    prompt = f";{prompt}" if prompt else ""
    line = f"{lead}{ids}{prompt}{tail}"
    if len(line) > RELAY_EMPTY_CHAIN_MAX:
        line = f"{lead}{prompt}{tail}"
    return line


def invalid_response_chat_cause(row: Mapping[str, Any]) -> str:
    """Chat wording of a rejected billed response: ``empty reply`` for the
    0-block shape. The raw ``stop_reason=…, 0 content blocks, N out`` stays in
    the route-changes log and the ledger (t_6eddafcd)."""
    fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
    if fl.get("content_blocks") == 0:
        return "empty reply"
    return invalid_response_cause(row)


def _invalid_response_body(row: Mapping[str, Any], seat_names: bool) -> str:
    """``<cause> · hop=relay-200 · sub=<seat>``: the relay ANSWERED 200 (the
    fault is box/upstream side, not the relay hop) and named the seat in
    ``x-pool-served-by``. Never ``(hop unknown, sub unknown)``."""
    fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
    prov = str(row.get("from_provider") or "").strip().lower()
    if prov.startswith("custom:"):
        prov = prov[len("custom:"):]
    relayed = pool_can(prov, "seat_attribution") or bool(fl.get("served_by") or fl.get("route_id"))
    hop = "relay-200" if relayed else "200"
    seat = row.get("seat") or fl.get("served_by")
    sub = (str(seat) if seat_names else "a sub") if seat and seat != "unknown" else "unknown"
    chain = _relay_empty_chain(row, seat_names)
    if chain:
        return chain
    return f"{invalid_response_chat_cause(row)} · hop={hop} · sub={sub}"


def _refusal_floor(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """The HTTP-200 refusal floor (``stash_refusal``) on a refusal row, else {}."""
    fl = row.get("floor")
    if not isinstance(fl, Mapping) or row.get("trigger_class") != "refusal":
        return {}
    return fl if fl.get("site") == "content_filter" else {}


def _refusal_body(row: Mapping[str, Any], seat_names: bool) -> str:
    """``content policy refusal (category=cyber) · hop=relay-200 · sub=sub-vps-11``
    plus `` · "<explanation>"`` when Anthropic gave one (t_5d79bfea). The relay
    answered 200 and named the seat: never ``(hop unknown, sub unknown)``."""
    fl = _refusal_floor(row)
    prov = str(row.get("from_provider") or "").strip().lower()
    if prov.startswith("custom:"):
        prov = prov[len("custom:"):]
    relayed = pool_can(prov, "seat_attribution") or bool(fl.get("served_by") or fl.get("route_id"))
    hop = "relay-200" if relayed else "200"
    seat = row.get("seat") or fl.get("served_by")
    sub = (str(seat) if seat_names else "a sub") if seat and seat != "unknown" else "unknown"
    cat = f" (category={fl['category']})" if fl.get("category") else ""
    expl = f' · "{fl["explanation"]}"' if fl.get("explanation") else ""
    return f"content policy refusal{cat} · hop={hop} · sub={sub}{expl}"


def _bridge_code(row: Mapping[str, Any]) -> Optional[str]:
    from agent.fallback_capability import bridge_code_entry

    code = str(row.get("bridge_code") or "").strip().lower()
    return code if bridge_code_entry(code) else None


def _bridge_code_body(row: Mapping[str, Any], seat: str, cause: str) -> str:
    """``interactive session busy — 409 tui_busy at the bridge (ours, not
    Anthropic) on sub-vps-23; this session's previous turn is still running``
    (t_5d79bfea). The body's machine code says the bridge wrote it, whatever
    hop the relay stamped."""
    from agent.fallback_capability import bridge_code_entry, bridge_code_where

    code = _bridge_code(row) or ""
    entry = bridge_code_entry(code)
    st = row.get("http_status") or "error"
    where = bridge_code_where(code)
    seat_seg = f" on {seat}" if seat != SUB_UNKNOWN else f" ({SUB_UNKNOWN})"
    detail = f"; {entry.detail}" if entry.detail else ""
    reporter = "the DPX alias layer" if code.startswith("contentalias:") else "the bridge"
    origin = (f" ({LANE_INCAPABLE_NOT_ANTHROPIC})" if entry.ours
              else "" if where.startswith("reported by") else f" (reported by {reporter})")
    return (f"{cause} — {st} {code} {where}{origin}"
            f"{seat_seg}{detail}{_pool_context(row)}")


BUDGET_CUT_BEFORE_HEADERS = "relay sent no headers before the cut"
BUDGET_CUT_HEAD = "no reply within the turn budget"


def _credit_code(row: Mapping[str, Any]) -> Optional[str]:
    from agent.fallback_events import CREDIT_LANE_ERROR_CODES

    code = str(row.get("credit_code") or "").strip().lower()
    return code if code in CREDIT_LANE_ERROR_CODES else None


def _credit_lane_body(row: Mapping[str, Any], seat_names: bool) -> str:
    """``relay could not reach Anthropic through sub-vps-12 (TimeoutError),
    not re-sent`` (t_4c447d32): the credit-lane relay's own code, the seat and
    the exception its message named."""
    from agent.fallback_events import CREDIT_LANE_ERROR_CODES

    entry = CREDIT_LANE_ERROR_CODES[_credit_code(row) or ""]
    seat = row.get("seat")
    exc = f" ({row['credit_exc']})" if row.get("credit_exc") else ""
    # Upload-failed parts (credit_upstream_write_failed): dropped when absent.
    took = f" in {row['credit_limit_s']} s" if row.get("credit_limit_s") else ""
    try:
        # Stopped before the limit (a reset, not a timeout): say how long it ran.
        if float(row.get("credit_elapsed_s")) < float(row.get("credit_limit_s")):
            took = f", failed after {row['credit_elapsed_s']} s of {row['credit_limit_s']} s"
    except (TypeError, ValueError):
        pass
    size = f"{row['credit_mb']} MB, " if row.get("credit_mb") else ""
    if entry.seat_cause and seat and seat != "unknown":
        return entry.seat_cause.format(seat=str(seat) if seat_names else "a sub", exc=exc,
                                       took=took, size=size)
    pinned = refusal_phrase(row)
    if pinned:
        return pinned
    why = f" ({row['credit_why']})" if row.get("credit_why") else ""
    return entry.cause.format(why=why, took=took, size=size)


def _duet_entry(row: Mapping[str, Any]):
    """The ``fallback_events.DuetCode`` row of a claude-duet failover, else None."""
    if not row.get("duet_type"):
        return None
    from agent.fallback_events import duet_code_entry

    return duet_code_entry(row.get("duet_code"), row.get("duet_type"))


def _duet_body(row: Mapping[str, Any]) -> str:
    """``every claude-duet turn slot busy at our provider (ours, not Anthropic),
    nothing sent`` (t_64f7789f): the provider's own code, and for a lane name
    it passed through, that name."""
    return _duet_entry(row).cause.format(name=_duet_name(row.get("duet_code")))


def _duet_name(code: Any) -> str:
    """A pass-through lane name as it may appear in a chat notice: the provider
    relays whatever the lane named, so only identifier characters survive, capped
    (Prism d5e2d58e830d: no markup, mentions or line breaks in the banner)."""
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(code or ""))[:48]
    return name or "unnamed"


def _budget_cut_body(row: Mapping[str, Any], seat_names: bool) -> str:
    """``no first byte in 600 s on claude-alr (sub-vps-5)`` for a wall-budget cut
    (t_778185f3). The seat is the relay's ``x-pool-served-by`` when it answered
    headers before the cut; a cut before any header says so in words. A pool
    relay buffers the whole reply, so there it is ``no reply`` (no byte is ever
    visible before the turn ends), never a "first byte" claim (t_94a2b0e4). A
    lane with no seat concept (cpa, openrouter, ...) gets no seat clause."""
    cut = row.get("budget_cut") if isinstance(row.get("budget_cut"), Mapping) else {}
    lane = str(cut.get("lane") or row.get("from_provider") or "").strip() or "the lane"
    try:
        took = f" in {int(round(float(cut.get('elapsed_s'))))} s"
    except (TypeError, ValueError):
        took = " within the turn's budget"
    seat = row.get("seat") or cut.get("seat")
    if seat and seat != "unknown":
        seat_seg = f" ({seat if seat_names else 'a sub'})"
    elif _plain_provider({"from_provider": lane}):
        seat_seg = ""
    elif cut.get("headers_seen"):
        seat_seg = f" ({row.get('seat_absent') or SUB_UNKNOWN})"
    else:
        seat_seg = f" ({BUDGET_CUT_BEFORE_HEADERS})"
    from agent.fork_ext.relay_headers import pool_capability_lane

    what = "no reply" if pool_capability_lane(lane) else "no first byte"
    return f"{what}{took} on {lane}{seat_seg}"


CREDITS_CAUSE, PLAN_LIMIT_CAUSE = "out of credits", "plan limit"
_CREDIT_NEEDLES = ("run out of credits", "out of credits", "spending-limit", "spending limit",
                   "insufficient credits", "credit balance")
_WINDOW_WORDS = {"5h": "5h limit", "7d": "weekly limit", "7d_oi": "weekly limit",
                 "7d_sonnet": "Sonnet weekly limit"}


def window_words(window: Any) -> Optional[str]:
    """``weekly limit`` for the quota window ``7d``; None for a window without words."""
    return _WINDOW_WORDS.get(str(window or ""))


def _window_cause(row: Mapping[str, Any], t: str) -> Optional[str]:
    """``Fable 5h limit`` / ``weekly limit`` from the quota window the response
    named (``row["quota_window"]``, carried by the ledger from
    ``x-relay-quota-window`` or Anthropic's unified headers, t_94a2b0e4). None
    when the row carries no window: the text-derived wording stays."""
    words = _WINDOW_WORDS.get(str(row.get("quota_window") or ""))
    if not words:
        return None
    fable = "fable" in t or "fable" in str(row.get("from_model") or "").lower()
    if fable and not words.startswith("Sonnet"):
        return f"Fable {words}"
    return words


def _has_error_evidence(row: Mapping[str, Any]) -> bool:
    """True when the ledger captured error evidence it could not class: error
    text (``err_head``/``err_text``, or ``err_hash`` for statusless exception
    text) or an HTTP status. The runtime's own stale-call give-up text with no
    status is not evidence: it is the timeout class itself. One predicate for
    the head label and the detail, so the two cannot disagree (t_11b1ba0e,
    Prism 6dbcf5534935)."""
    if row.get("http_status") is not None:
        return True
    if row.get("stale_giveup"):
        return False
    return bool(row.get("err_head") or row.get("err_text") or row.get("err_hash"))


def _reason_only_cause(row: Mapping[str, Any]) -> Optional[str]:
    """The head label's own words for an unclassified row with no error
    evidence (no text, no HTTP status), or whose only text is the runtime's
    own stale-call give-up: the runtime reason is then the only classification
    there is, and the head already renders it, so the detail reads the same
    class instead of ``unclassified error`` (t_11b1ba0e: "(connection
    dropped): ... — unclassified error"). Any other text (``err_hash`` set by
    the ledger) keeps the floor and its dead-letter evidence. None when the
    reason has no label of its own (the head falls to its generic floor too)."""
    if _has_error_evidence(row):
        return None
    reason = row.get("display_reason") or row.get("reason")
    if not reason:
        return None
    from agent.chat_completion_helpers import (
        _fallback_reason_label,
        _fallback_reason_label_is_floor,
    )

    if _fallback_reason_label_is_floor(reason):
        return None
    return _fallback_reason_label(reason)


# Reasons the classifier sets only from the error itself (the exception type or
# the response body: ProviderStreamParseError, a decode error, Express's "Cannot
# POST /..."), never from an HTTP status alone. Their label is a class the evidence confirms, so an
# unclassified row carries it into the detail and the label keeps it (t_ee4cff33, Prism 7e069e2c6566).
# A reason missing here costs specificity ("unclassified error" in both), never a claim the detail lacks.
_EVIDENCE_CONFIRMED_REASONS = frozenset({
    "endpoint_not_found", "stream_parse", "decode_error", "account_blocked", "upstream_blocked", "region_blocked",
    "ssl_cert_verification", "image_corrupt", "image_too_large", "data_policy_denied",
    "guardrail_blocked", "model_entitlement", "incomplete_response", "malformed_conversation", "role_alternation",
    "invalid_encrypted_content", "multimodal_tool_content_unsupported", "reasoning_mandatory",
    "reasoning_configuration", "thinking_signature", "long_context_tier", "oauth_long_context_beta_forbidden",
    "llama_cpp_grammar_pattern"})


def _confirmed_reason_cause(row: Mapping[str, Any]) -> Optional[str]:
    """The reason's own label when the classifier read it off the error itself
    (``_EVIDENCE_CONFIRMED_REASONS``), ``out of credits`` for a billing 402; None otherwise."""
    reason = row.get("display_reason") or row.get("reason")
    if row.get("reason") == "billing" and row.get("http_status") == 402:  # vendors word it freely
        return PLAN_LIMIT_CAUSE if row.get("usage_window") else CREDITS_CAUSE  # a spent plan may still hold credits
    value = getattr(reason, "value", reason)
    # ``context_overflow`` is also a guess for a bare 400 on a large session: only the provider's words confirm it.
    said_too_long = value == "context_overflow" and any(
        p in f"{row.get('err_head') or ''}\n{row.get('err_text') or ''}".lower() for p in _CONTEXT_OVERFLOW_PATTERNS)
    if value not in _EVIDENCE_CONFIRMED_REASONS and not said_too_long:
        return None
    from agent.chat_completion_helpers import _fallback_reason_label
    return _fallback_reason_label(reason)


def _cause_phrase(row: Mapping[str, Any]) -> str:
    cls = row.get("trigger_class") or "unclassified"
    if cls == "unclassified" and row.get("display_reason") == "content_policy_blocked":
        # The caller's display class (Codex safety text, error_classifier
        # ``display_reason``) names what the ledger could not: rider and label
        # agree; routing still uses trigger_class (t_b163e2e6).
        cls = "refusal"
    if cls == "unclassified":
        by_reason = _reason_only_cause(row) or _confirmed_reason_cause(row)
        if by_reason:
            return by_reason
    if cls == INVALID_RESPONSE_CLASS:
        return invalid_response_cause(row)
    if cls == LANE_INCAPABLE_CLASS and not _bridge_code(row):
        return _lane_incapable_cause(row)
    t = str(row.get("err_head") or row.get("err_text") or "").lower()
    bcode = _bridge_code(row)
    if bcode:
        from agent.fallback_capability import bridge_code_entry

        stated = bridge_code_entry(bcode).cause
        if stated:
            return stated
        if cls == LANE_INCAPABLE_CLASS:
            return LANE_INCAPABLE_CAUSE
    if cls == "conn":
        if "reset" in t:
            return "connection reset"
        if "connect" in t and "time" in t:
            return "connect timeout"
        if "incomplete" in t:
            return "incomplete read"
        if row.get("relay_error") == SEAT_TIMEOUT_RELAY_ERROR:
            return SEAT_TIMEOUT_CAUSE
        if row.get("relay_error") == "pool deadline exceeded":
            return RELAY_DEADLINE_CAUSE
        if "timed out" in t or "timeout" in t:
            # t_6eddafcd: "read timeout" only when the CLIENT's read timed out.
            if (row.get("socket_cause") == "read_timeout"
                    or row.get("exc_name") in _CLIENT_READ_TIMEOUT_EXC):
                return "read timeout"
            return "timed out"
        return "connection error"
    if cls == "pool_pressure":
        if "replayed history no longer matches" in t:
            return _session_demoted_cause(t)
        if "draining-for-deploy" in t or ("drain" in t and "deploy" in t):
            return RELAY_DRAIN_CAUSE
        if "startup deadline" in t:
            return BOX_STARTUP_CAUSE
        if "interactive session slot" in t or "cli children" in t:
            return BOX_CAPACITY_CAUSE
        if "burn" in t:
            return "new account's per-minute limit"
        if "newly-activated" in t or "young" in t:
            return "new account's traffic limit"
        if "capacity" in t:
            from agent.fork_ext.relay_quota import pool_pressure_label

            pp = row.get("pool_pressure")
            if isinstance(pp, Mapping):
                return pool_pressure_label(pp)
            return "pool at capacity"
        if "overloaded" in t or row.get("http_status") == 529:
            return "upstream overloaded"
        if "drain" in t:
            return "seat set aside for maintenance"
        from agent.fork_ext.relay_quota import pool_pressure_label

        pp = row.get("pool_pressure")
        if isinstance(pp, Mapping):
            return pool_pressure_label(pp)
        return "relay unavailable"
    if cls in ("quota_model", "quota_seat"):
        if "out of extra usage" in t:
            return EXTRA_USAGE_EXHAUSTED_CAUSE
        if (row.get("class_source") == "text" and "no eligible sub" in t
                and "requested model" not in t and not row.get("quota_window")
                and "capped" not in t):
            from agent.fork_ext.relay_quota import pool_pressure_label

            pp = row.get("pool_pressure")
            if isinstance(pp, Mapping):
                return pool_pressure_label(pp)
            return "relay unavailable"
        if "budget" in t and "capped" in t:
            # Name the model and say "not account-wide" only when the relay's own text scopes the cap
            # to the requested model (#188 follow-up, Prism 341f2b8e51c2); a bare or account budget cap
            # keeps the spec-pinned wording (route-notice spec rev12 §4.8).
            if "requested model" not in t and "other models" not in t:
                return "model budget capped"
            model = str(row.get("from_model") or "the requested model")
            provider = str(row.get("from_provider") or "the requested provider")
            return (f"model budget capped for {model} via {provider} "
                    "(model-specific, not account-wide)")
        windowed = _window_cause(row, t)
        if windowed and quota_window_from_text(t) is None:
            # A synthetic no-eligible refusal can still carry the rejected window.
            return windowed
        if "no eligible sub" in t:
            return "no eligible sub for the model"
        weekly = quota_window_from_text(t) == "7d"
        if "fable" in t:
            return "Fable weekly limit" if weekly else "Fable limit"
        if quota_window_from_text(t) == "5h":
            return "5h session limit"
        if weekly:
            return "weekly limit"
        return "model quota exhausted" if cls == "quota_model" else "seat quota exhausted"
    if cls == "rate_upstream" and row.get("quota_window"):
        # A 429 whose response named a quota window is a spent allowance, not
        # request-rate limiting (spec §F1/§F3 defense in depth, t_94a2b0e4).
        return _window_cause(row, t) or "account rate limit"
    if cls == "auth" and "third-party apps" in t:
        return THIRD_PARTY_CAUSE
    if cls in ("auth", "unclassified") and any(n in t for n in _CREDIT_NEEDLES):
        # "credit exhausted" over "OAuth revoked (401)" (t_94a2b0e4) or over
        # "unclassified error" (t_2ff17f3d: the runtime labels it billing): one cause.
        return CREDITS_CAUSE
    return {
        "rate_upstream": "account rate limit",
        "refusal": "content policy refusal",
        "auth": "OAuth revoked (401)",
        PAYLOAD_TOO_LARGE_CLASS: PAYLOAD_TOO_LARGE_CAUSE,
    }.get(cls, UNCLASSIFIED_CAUSE)


def _seat_token(row: Mapping[str, Any], seat_names: bool) -> str:
    seat = row.get("seat")
    cls = row.get("trigger_class")
    if (not seat and cls in RELAY_QUOTA_CLASSES and is_relay_pinned(row.get("from_provider"))
            and not is_direct_pin(row.get("from_provider"))):
        # A pin's refusal speaks for its one seat; the relay never re-routed it,
        # so it says nothing about the rest of the pool (t_b163e2e6).
        return str(row.get("from_provider")) if seat_names else "a sub"
    if (cls == "quota_model" and not is_direct_pin(row.get("from_provider"))
            and (not seat or row.get("pool_wide"))):
        return "all subs"
    # A seatless relay quota_seat with zero eligible seats is pool-wide too:
    # the relay classes it quota_seat only because a seat recovers at a known
    # time (t_d6227140). "sub unknown" is for genuinely missing evidence.
    if (cls == "quota_seat" and not is_direct_pin(row.get("from_provider"))
            and ((not seat and row.get("pool_eligible") == 0) or row.get("pool_wide"))):
        return "all subs"
    if not seat or seat == "unknown":
        return SUB_UNKNOWN
    return str(seat) if seat_names else "a sub"


def _hop_segment(hop: Optional[str], seat: str, status: Any) -> str:
    # A 200 with an error is the error event a relay sent in-stream (t_2ff17f3d).
    st = "in-stream error" if status == 200 else status if status else "error"
    if seat == SUB_UNKNOWN:
        known = {
            "client→relay": "to the relay",
            "relay": "at the relay",
            "relay→bridge": "to the bridge",
            "bridge→anthropic": f"(Anthropic {st}) from the bridge",
            "client→proxy": "to the proxy",
            "proxy→anthropic": f"(Anthropic {st}) via the proxy",
            "client→bridge": "to the bridge (direct)",
            "client→cli": "to the CLI (direct)",
            "cli→anthropic": f"(Anthropic {st}) via the CLI",
            "bridge→dpx": "at the DPX alias layer (ours, not Anthropic)",
        }.get(hop or "")
        return f"{known} ({SUB_UNKNOWN})" if known else _HOP_SUB_UNKNOWN_SEG
    return {
        "client→relay": f"to the relay for {seat}",
        "relay": f"at the relay on {seat}",
        "relay→bridge": f"to {seat} bridge",
        "bridge→anthropic": f"(Anthropic {st}) on {seat}",
        "client→proxy": f"to {seat} proxy",
        "proxy→anthropic": f"(Anthropic {st}) via {seat} proxy",
        "client→bridge": f"to {seat} bridge (direct)",
        "client→cli": f"to {seat} CLI (direct)",
        "cli→anthropic": f"(Anthropic {st}) via {seat} CLI",
        "bridge→dpx": f"at the DPX alias layer (ours, not Anthropic) on {seat}",
    }.get(hop or "", _unknown_hop_on(seat))


def _unknown_hop_on(seat: str) -> str:
    """``on <seat> (hop unknown)``; an all-subs claim spans every seat, so it
    has no single hop to be unknown (t_11b1ba0e: "model quota exhausted on all
    subs (hop unknown)" while the relay logged each seat it tried)."""
    return "on all subs" if seat == "all subs" else f"on {seat} ({HOP_UNKNOWN})"


def _hms(ts: float, tz: Optional[_dt.tzinfo]) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(float(ts), tz)


def _count_window(row: Mapping[str, Any], tz: Optional[_dt.tzinfo]) -> Tuple[str, str]:
    attempts = int(row.get("attempts") or 1)
    first = row.get("first_err_ts") or row.get("ts") or row.get("last_err_ts")
    last = row.get("last_err_ts") or first
    prefix = f"{attempts}x " if attempts > 1 else ""
    if first is None:
        return prefix, "time ?"
    a = _hms(first, tz)
    if attempts <= 1 or last is None:
        return prefix, a.strftime("%H:%M:%S")
    b = _hms(last, tz)
    if b.strftime("%H:%M") == a.strftime("%H:%M"):
        return prefix, f"{a.strftime('%H:%M:%S')}-{b.strftime('%S')}"
    return prefix, f"{a.strftime('%H:%M:%S')}-{b.strftime('%H:%M:%S')}"


def _banner_seats(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Copy of ``row`` whose relay-sent seat names are bounded for the banner (one
    printable line, 30 chars). The ledger row keeps the verbatim seat (t_67969ec8,
    Prism #606 1d16abfcfca0)."""
    from agent.fallback_cause import bounded_seat

    out = dict(row)
    for key in ("seat", "same_err_prev_seat"):
        if isinstance(out.get(key), str) and out[key]:
            out[key] = bounded_seat(out[key])
    return out


def format_cause_rider(row: Mapping[str, Any], *, seat_names: bool = True,
                       tz: Optional[_dt.tzinfo] = None,
                       floors: Optional[List[str]] = None) -> str:
    """Four mandatory fields: cause, hop, sub, count+window (§4.8).

    Built from the Phase 1 ``fallback_events`` row dict. A direct pin's
    missing seat/hop are derived locally (:func:`fill_pin_evidence`); a
    genuinely unknown hop/sub renders as ``hop unknown`` / ``sub unknown``,
    never omitted or guessed. ``floors``, when given, is extended with the
    floor branches the cause rendered from (``FLOOR_CAUSE``: the cause fell to
    ``unclassified error``; ``FLOOR_HOP_SUB``: ``(hop unknown, sub unknown)``).
    """
    row = _banner_seats(fill_pin_evidence(row))
    body, hit = _cause_body(row, seat_names, tz)
    if floors is not None:
        floors.extend(hit)
    body = _seat_absent_words(row, body)
    reset = row.get("quota_reset_at")
    nxt = _next_seat_clause(row)
    if nxt:
        # t_18148399: the relay said when the next seat frees; the upstream
        # (weekly) reset is when the LAST one does, so it would mislead here.
        m = _TRAILING_WINDOW_RE.search(body)
        body = f"{body[:m.start()]}{nxt}{body[m.start():]}" if m else body + nxt
        reset = None
    # A 429 that named its quota window and a reset beyond the turn is a spent allowance
    # the primary is benched for: say when it resets (t_b7884174: "weekly limit"
    # with no reset, the reset 4.3 days out). A short Retry-After stays unsaid.
    _windowed_429 = False
    if row.get("trigger_class") == "rate_upstream" and row.get("quota_window"):
        from agent.retry_utils import RETRY_AFTER_CAP_RATE_LIMIT_S
        try:
            _windowed_429 = float(reset) - float(row.get("ts")) > RETRY_AFTER_CAP_RATE_LIMIT_S
        except (TypeError, ValueError):
            _windowed_429 = False
    if ((row.get("trigger_class") in ("quota_model", "quota_seat") or _windowed_429)
            and isinstance(reset, (int, float)) and not isinstance(reset, bool)
            and "reset" not in body):
        at = _hms(reset, tz).strftime("%Y-%m-%d %H:%M %Z").strip()
        m = _TRAILING_WINDOW_RE.search(body)
        tail = f"; upstream reset {at}"
        body = f"{body[:m.start()]}{tail}{body[m.start():]}" if m else body + tail
    wait = _cause_wait_clause(row)
    if wait:
        m = _TRAILING_WINDOW_RE.search(body)
        body = f"{body[:m.start()]}{wait}{body[m.start():]}" if m else body + wait
    return body + same_error_rider(row, seat_names=seat_names, tz=tz)


_TRAILING_WINDOW_RE = re.compile(r", (?:\d\d:\d\d:\d\d[-:\d]*|time \?)$")


def _next_seat_clause(row: Mapping[str, Any]) -> str:
    """``; no seat for ~6 min`` when a relay quota_seat row carries the relay's
    ``next_seat_in_s`` (its Retry-After, spec D2), else ``""``."""
    s = row.get("next_seat_in_s")
    if (row.get("trigger_class") != "quota_seat" or isinstance(s, bool)
            or not isinstance(s, (int, float)) or not 0 < s < float("inf")):
        return ""
    mins = max(1, round(float(s) / 60))
    span = f"~{mins} min" if mins < 90 else f"~{round(float(s) / 3600)} h"
    return f"; no seat for {span}"


def _cause_wait_clause(row: Mapping[str, Any]) -> str:
    """t_94a2b0e4 (spec §F1): the attempt block ended on a harness timer after a
    recorded error. The rider above names that error; this states the wait, so
    a Retry-After sleep never reads as "no first byte" or a stall."""
    cw = row.get("cause_wait")
    if not isinstance(cw, Mapping):
        return ""

    def _s(v: Any) -> Optional[int]:
        try:
            return int(round(float(v)))
        except (TypeError, ValueError):
            return None

    slept, moved = _s(cw.get("slept_s")), _s(cw.get("cut_elapsed_s")) or _s(cw.get("waited_s"))
    if slept:
        return f"; retried after a {slept} s wait, moved on at {moved} s" if moved else \
            f"; retried after a {slept} s wait"
    return f"; moved on after {moved} s" if moved else ""


def _seat_absent_words(row: Mapping[str, Any], body: str) -> str:
    """t_94a2b0e4 (spec §F2): a pooled row with no seat says WHY in words
    (``relay sent no seat`` / ``relay sent no headers``, set by the ledger from
    the attempt block's relay headers), never a bare ``sub unknown``. A row
    without that evidence (hand-built, recovery) keeps the old wording."""
    from agent.fallback_events import SEAT_ABSENT_NO_HEADERS

    absent = row.get("seat_absent")
    if not absent or row.get("seat"):
        return body
    # No headers at all means no hop header either: "relay sent no headers"
    # already says why, so it does not also claim "hop unknown" (t_11b1ba0e).
    both = f"({absent})" if absent == SEAT_ABSENT_NO_HEADERS else f"({HOP_UNKNOWN}, {absent})"
    return body.replace(f"({SUB_UNKNOWN})", f"({absent})").replace(_HOP_SUB_UNKNOWN_SEG, both)


def cause_rider_with_floors(row: Mapping[str, Any], *, seat_names: bool = True,
                            tz: Optional[_dt.tzinfo] = None) -> Tuple[str, Tuple[str, ...]]:
    """:func:`format_cause_rider` text plus the floor branches it rendered from."""
    hit: List[str] = []
    text = format_cause_rider(row, seat_names=seat_names, tz=tz, floors=hit)
    return text, tuple(hit)


def _fable_allowance_tail(row: Mapping[str, Any],
                          tz: Optional[_dt.tzinfo]) -> Optional[str]:
    """``Fable weekly allowance exhausted on N/M seats; earliest reset
    <local Day HH:MM>`` when the relay stated the shared-snapshot allowance
    (``x-pool-fable-allowance``) on a model-quota failure and at least one
    seat is exhausted. Nothing about lanes or seats: the header already names
    the destination (Ace 2026-10-17 11:58, claude-pool t_c61937cd)."""
    fa = row.get("fable_allowance")
    if (row.get("trigger_class") not in ("quota_model", "quota_seat")
            or not isinstance(fa, Mapping)):
        return None
    n, m = fa.get("exhausted"), fa.get("of")
    if not isinstance(n, int) or not isinstance(m, int) or n <= 0 or m <= 0:
        return None
    text = f"Fable weekly allowance exhausted on {n}/{m} seats"
    reset = fa.get("earliest_reset")
    if isinstance(reset, (int, float)) and not isinstance(reset, bool):
        at = _hms(reset, tz)
        text += f"; earliest reset {at.strftime('%a %H:%M')}"
    return text


def _cause_body(row: Mapping[str, Any], seat_names: bool,
                tz: Optional[_dt.tzinfo]) -> Tuple[str, Tuple[str, ...]]:
    prefix, window = _count_window(row, tz)
    fable_tail = _fable_allowance_tail(row, tz)
    if fable_tail is not None:
        return f"{prefix}{fable_tail}, {window}", ()
    if door_head(row):
        # The lane door stated its own cause (t_ee435256): never "cause not stated".
        return f"{prefix}{door_rider(row)}, {window}", ()
    if pin_refusal_head(row):
        return f"{prefix}{pin_refusal_rider(row)}, {window}", ()
    if local_refusal_head(row):
        return f"{prefix}{local_refusal_rider(row)}, {window}", ()
    if row.get("trigger_class") == NO_FIRST_BYTE_BUDGET_CLASS:
        return f"{prefix}{_budget_cut_body(row, seat_names)}, {window}", ()
    _fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
    if row.get("trigger_class") == INVALID_RESPONSE_CLASS and (
            _fl.get("served_by") or not _plain_provider(row)):
        # A pool seat answered the rejected 200 (x-pool-served-by): name it,
        # whatever the provider label (t_d35beb85).
        return f"{prefix}{_invalid_response_body(row, seat_names)}, {window}", ()
    if _refusal_floor(row) and (_refusal_floor(row).get("served_by") or not _plain_provider(row)):
        # A pool seat answered the refusal 200 (x-pool-served-by): name it (t_5d79bfea).
        return f"{prefix}{_refusal_body(row, seat_names)}, {window}", ()
    if _credit_code(row):
        # The credit-lane relay stated cause and seat in its own body (t_4c447d32).
        return f"{prefix}{_credit_lane_body(row, seat_names)}, {window}", ()
    if _duet_entry(row):
        # The claude-duet provider named its own code (t_64f7789f).
        return f"{prefix}{_duet_body(row)}, {window}", ()
    if _plain_provider(row):
        # The banner ends after the vendor's words when there are any (Ace,
        # 2026-09-27: no relay legs, no seats, nothing after the cause).
        cause = _provider_cause(row)
        floors = (FLOOR_CAUSE,) if cause.startswith(UNCLASSIFIED_CAUSE) else ()
        text = f"{prefix}{cause}" if row.get("provider_message") else f"{prefix}{cause}, {window}"
        return text, floors
    if relay_conn_without_evidence(row):
        return f"{prefix}{_relay_conn_cause(row, tz)}, {window}", ()
    seat = _seat_token(row, seat_names)
    if row.get("trigger_class") == LANE_INCAPABLE_CLASS and row.get("lane_code"):
        # The relay's hop header says bridge->upstream for a bridge 400 it
        # passed through; the body code says the bridge/relay itself refused
        # the shape. Name our hop, never "(Anthropic 400)" (t_1ed37625).
        return f"{prefix}{_lane_incapable_body(row, seat)}, {window}", ()
    if _bridge_code(row):
        # Any other bridge machine code: ours, not Anthropic (t_5d79bfea).
        return f"{prefix}{_bridge_code_body(row, seat, _cause_phrase(row))}, {window}", ()
    if row.get("trigger_class") == LANE_INCAPABLE_CLASS:
        return f"{prefix}{_lane_incapable_body(row, seat)}, {window}", ()
    hop = normalize_hop(row.get("hop"))
    cause = _cause_phrase(row)
    if (cause in ("relay unavailable", "relay quota exhausted", "relay transport unavailable")
            and not row.get("seat") and hop in (None, "relay")
            and not is_direct_pin(row.get("from_provider"))):
        from agent.fork_ext.relay_quota import pool_pressure_text

        pp = row.get("pool_pressure")
        if isinstance(pp, Mapping):
            return f"{prefix}{pool_pressure_text(pp)}, {window}", ()
        refusal = ("no eligible subscription" if "no eligible sub" in str(row.get("err_head") or "").lower()
                   else "request refused")
        return f"{prefix}{cause}: {refusal} (cause not stated), {window}", ()
    if _is_pool_wide_relay_busy(row, hop, cause):
        if cause == RELAY_DRAIN_CAUSE:
            return f"{prefix}{cause} (at the relay), {window}", ()
        cap = _fable_cap_busy(row)
        if cap is not None:
            # t_634b4ddf: the busy refusal is the per-model allowance remainder.
            from agent.fork_ext.relay_quota import fable_cap_busy_text

            return f"{prefix}{fable_cap_busy_text(cap, tz)}, {window}", ()
        from agent.fork_ext.relay_quota import pool_pressure_text

        pp = row.get("pool_pressure")
        if isinstance(pp, Mapping):
            # t_b0c67f3e: the refusal stated the numbers it was decided on.
            return f"{prefix}{pool_pressure_text(pp)}, {window}", ()
        return f"{prefix}relay busy: all subs at capacity (at the relay), {window}", ()
    if cause == SEAT_TIMEOUT_CAUSE:
        return f"{prefix}{_seat_timeout_body(row, seat)}{_pool_context(row)}, {window}", ()
    seg = _hop_segment(hop, seat, row.get("http_status"))
    floors = tuple(f for f, hit in ((FLOOR_CAUSE, cause == UNCLASSIFIED_CAUSE),
                                    (FLOOR_HOP_SUB, seg == _HOP_SUB_UNKNOWN_SEG)) if hit)
    # "all subs" already says the pool had no other seat (t_d6227140).
    pool = "" if seat == "all subs" else _pool_context(row)
    return f"{prefix}{cause} {seg}{pool}, {window}", floors


# ── same-error re-failover backoff (t_7f2ced0d) ───────────────────────────
# A primary return whose first call fails with the SAME normalized error
# (``fallback_events.err_hash``) as the failover that preceded it learned
# nothing new and paid a cold cache write on the fallback. Measured
# 2026-09-30, session 20260929_140138_45a33cbb: apr/fable -> bpr/opus at
# 14:01:40, 14:19:43 and 14:29:58, each one 2-3 s after a turn-boundary
# return, same 400 on sub-vps-15 each time.
#
# Re-failover counts as "the same" when it lands within this many seconds of
# the return. Measured return -> re-failover gaps were 2-3 s (pre-stream 400);
# 60 s also covers a slow first byte without catching a genuinely new episode.
SAME_ERR_RETURN_WINDOW_S = 60.0
# First backoff. Today's recovery cadence is one try per user turn: measured
# returns came 18 min (14:01 -> 14:19) and 10 min (14:19 -> 14:29) apart, so
# 20 min doubles the shortest observed window and skips at least one return.
SAME_ERR_BACKOFF_BASE_S = 20 * MIN
# Ceiling. The same 400 on the same session was seen 09-29 14:02 and again
# 09-30 13:41-14:29, so this condition outlives any doubling; 4 h (the
# legacy unattributed-backoff ceiling in try_activate_fallback) still probes
# a few times a day so a fixed seat or a relay rebind is found the same day.
SAME_ERR_BACKOFF_CEILING_S = 4 * HOUR


def same_error_backoff(prev: Optional[Mapping[str, Any]], *, err_hash: Optional[str],
                       now: float, last_return_ts: Optional[float],
                       seat: Optional[str] = None,
                       route: Tuple[Any, Any] = ("", "")) -> Dict[str, Any]:
    """Next same-error episode for a failover of ``route`` with ``err_hash``.

    ``prev`` is the episode the previous PRIMARY failover left (``{}``/None if
    none). Returns ``{route, err_hash, ts, seat, repeats, backoff_s, prev_ts,
    prev_seat}``: ``backoff_s`` is None unless this failover repeats ``prev``'s
    route AND hash within :data:`SAME_ERR_RETURN_WINDOW_S` of a primary
    return, in which case it is ``min(BASE * 2**(repeats-1), CEILING)`` and
    ``prev_ts`` / ``prev_seat`` name the earlier failure for the rider. Pure.
    """
    prev = dict(prev or {})
    route_l = list(_norm_pm(*route))
    repeat = bool(
        err_hash and prev.get("err_hash") == err_hash
        and list(prev.get("route") or ()) == route_l
        and last_return_ts is not None
        and isinstance(prev.get("ts"), (int, float)) and prev["ts"] <= last_return_ts
        and 0.0 <= now - float(last_return_ts) <= SAME_ERR_RETURN_WINDOW_S)
    repeats = int(prev.get("repeats") or 0) + 1 if repeat else 0
    backoff = (min(SAME_ERR_BACKOFF_BASE_S * (2 ** (repeats - 1)), SAME_ERR_BACKOFF_CEILING_S)
               if repeat else None)
    return {
        "route": route_l, "err_hash": err_hash, "ts": now,
        "seat": (seat or prev.get("seat")) if repeat else seat,
        "repeats": repeats, "backoff_s": backoff,
        "prev_ts": prev.get("ts") if repeat else None,
        "prev_seat": prev.get("seat") if repeat else None,
    }


def _dur(s: float) -> str:
    s = int(round(s))
    if s < HOUR:
        return f"{max(1, s // 60)}m"
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if m else f"{h}h"


def same_error_rider(row: Mapping[str, Any], *, seat_names: bool = True,
                     tz: Optional[_dt.tzinfo] = None) -> str:
    """``; same error as 14:19:43 on sub-vps-15; backing off to 40m`` when the
    row carries a same-error backoff, else ''."""
    backoff, prev_ts = row.get("same_err_backoff_s"), row.get("same_err_prev_ts")
    if not isinstance(backoff, (int, float)) or not isinstance(prev_ts, (int, float)):
        return ""
    seat = row.get("same_err_prev_seat") or row.get("seat")
    where = f" on {seat if seat_names else 'a sub'}" if seat and seat != "unknown" else ""
    return (f"; same error as {_hms(prev_ts, tz).strftime('%H:%M:%S')}{where}; "
            f"backing off to {_dur(backoff)}")


_VENDOR_NAMES = {"openrouter": "OpenRouter", "openai-codex": "OpenAI", "openai": "OpenAI",
                 "xai": "xAI", "anthropic": "Anthropic", "nous": "Nous Portal",
                 "gemini": "Google", "google": "Google", "deepseek": "DeepSeek"}


def _plain_provider(row: Mapping[str, Any]) -> bool:
    """True for a failover FROM a provider with no relay/hop/sub concept
    (openrouter, openai-codex, xai, ...). "hop" and "sub" are relay-pool
    vocabulary for the claude-* lanes; elsewhere "(hop unknown, sub unknown)"
    is noise (t_a8dc8b21). A row without ``from_provider``, or with any relay
    evidence (hop/seat), keeps the relay rider."""
    prov = str(row.get("from_provider") or "").strip().lower()
    if prov.startswith("custom:"):  # relay lanes can be recorded as custom:claude-apr/-apx-N
        prov = prov[len("custom:"):]
    if not prov or prov.startswith("claude-"):
        return False
    return not (row.get("hop") or row.get("seat"))


_LOOPBACK_HOSTS = ("127.", "localhost", "::1", "[::1]")
# Failures before the relay answered. "incomplete read" / "read timeout" can
# be a mid-stream drop after the relay picked a seat, so they keep the rider.
_PRE_ANSWER_CONN = ("connection error", "connection reset", "connect timeout")


def relay_conn_without_evidence(row: Mapping[str, Any]) -> bool:
    """A pooled relay lane's connection failure with no relay evidence (no
    hop, seat, relay header or HTTP status): the relay never answered, so there is no
    hop or sub to name (t_21bba7dc: "connection error (hop unknown, sub
    unknown)" while relay-autodeploy restarted the local relay)."""
    if row.get("trigger_class") != "conn":
        return False
    prov = str(row.get("from_provider") or "").strip().lower()
    if prov.startswith("custom:"):
        prov = prov[len("custom:"):]
    if not prov.startswith("claude-") or is_direct_pin(prov):
        return False
    if normalize_hop(row.get("hop")) or (row.get("seat") and row.get("seat") != "unknown"):
        return False
    if row.get("class_source") in ("relay_header", "relay_stream", "relay_probe") or row.get("relay_synthetic"):
        return False
    if row.get("http_status") is not None:  # an HTTP status means the relay answered
        return False
    return _cause_phrase(row) in _PRE_ANSWER_CONN


def _relay_conn_cause(row: Mapping[str, Any], tz: Optional[_dt.tzinfo]) -> str:
    addr = str(row.get("relay_addr") or "").strip()
    if not addr:
        name = "the relay"
    elif addr.lower().startswith(_LOOPBACK_HOSTS):
        name = f"local relay {addr}"
    else:
        name = f"relay {addr}"
    if _cause_phrase(row) == "connect timeout":
        text = f"{name} did not accept the connection"
    else:
        text = f"{name} dropped the connection before answering"
    up = row.get("relay_up")
    if up and row.get("relay_up_ts") is not None:
        text += f"; relay back up {_hms(row['relay_up_ts'], tz).strftime('%H:%M:%S')}"
    elif up is False:
        text += "; relay not reachable"
    return text


def _provider_cause(row: Mapping[str, Any]) -> str:
    """Cause for a non-relay provider: whose limit tripped, then the vendor's
    own words. "account rate limit" only when the vendor says "account"."""
    prov = str(row.get("from_provider") or "").strip().lower()
    vendor = _VENDOR_NAMES.get(prov, prov)
    scope = row.get("provider_scope")
    msg = row.get("provider_message")
    status = row.get("http_status")
    text = str(msg or row.get("err_head") or "").lower()
    cls = row.get("trigger_class")
    if scope == "credits":
        cause = f"out of {vendor} credits"
    elif scope == "byok":
        cause = "rate limit on the upstream provider's own key (BYOK), not your account or credits"
    elif scope == "upstream":
        cause = f"rate limit at {vendor}'s upstream provider, not your account"
    elif scope == "platform":
        cause = f"{vendor} rate limit on your key"
    elif cls == "rate_upstream":
        cause = "account rate limit" if "account" in text else "rate limit"
    else:
        cause = _cause_phrase(row)
    if msg:
        head = f"{vendor} {status}" if status else vendor
        cause += f'; {head} said "{msg}"'
    return cause


def _is_pool_wide_relay_busy(row: Mapping[str, Any], hop: Optional[str], cause: str) -> bool:
    """A pooled lane's pool_pressure refusal that names no seat was decided AT the
    relay before any seat was chosen ("pool at capacity"): there is no seat to name
    and the hop is known. t_e17de574: rendered "relay busy (hop unknown, sub
    unknown)" through a 9-minute tailnet outage, which read as missing data."""
    return (row.get("trigger_class") == "pool_pressure"
            and not row.get("seat") and hop in (None, "relay")
            and cause in ("relay busy", "pool at capacity", RELAY_DRAIN_CAUSE)
            and not is_direct_pin(row.get("from_provider")))


def _fable_cap_busy(row: Mapping[str, Any]) -> Optional[dict]:
    """t_634b4ddf: a pool-wide "relay busy" refusal for Fable while the relay's
    allowance header says <= 2 seats have Fable allowance left: the remainder of
    the per-model weekly cap is busy, not the pool."""
    if not _is_pool_wide_relay_busy(row, normalize_hop(row.get("hop")), _cause_phrase(row)) \
            or _cause_phrase(row) not in ("relay busy", "pool at capacity"):
        return None
    from agent.fork_ext.relay_quota import fable_cap_busy

    return fable_cap_busy(row)


FABLE_CAP_HEAD = "Fable weekly cap"


_CONNECT_FAILED_TEXTS = ("upstream connect timed out", "connection refused")
_CONNECT_FAILED_CAUSES = frozenset({"dns", "connect_refused", "connect_timeout"})
_CONNECT_FAILED_EXCS = frozenset({"ConnectError", "ConnectTimeout"})


def never_connected(row: Mapping[str, Any]) -> bool:
    """The row shows that the failed attempt never had a connection. The relay's ``upstream unreachable`` does
    not show it: the relay also says that of a seat that connected and then never answered."""
    text = f"{row.get('err_head') or ''} {row.get('err_text') or ''}".lower()
    if any(t in text for t in _CONNECT_FAILED_TEXTS):
        return True
    if row.get("http_status") is not None:  # somebody answered: an exception in the chain is an earlier attempt's
        return False
    raw = row.get("_dead_letter") if isinstance(row.get("_dead_letter"), Mapping) else {}
    return (row.get("socket_cause") in _CONNECT_FAILED_CAUSES
            or not _CONNECT_FAILED_EXCS.isdisjoint((row.get("exc_name"), *(raw.get("exc_chain") or ()))))


def head_label_override(row: Mapping[str, Any]) -> Optional[str]:
    """The one head-label byte change (§4.8): relay-sourced conn/pool_pressure
    name the real cause instead of the status-derived ``rate limit``. When
    this returns a label, ``_quota_window_suffix`` is not applied."""
    cls = row.get("trigger_class")
    ccode = _credit_code(row)
    if ccode:
        # The credit-lane relay's own code names what happened (t_4c447d32).
        from agent.fallback_events import credit_lane_head

        return credit_lane_head(ccode, row.get("credit_exc"))
    duet = _duet_entry(row)
    if duet:
        # The claude-duet provider's own code names what happened (t_64f7789f).
        return duet.head
    door = door_head(row)
    if door:
        return door
    pin = pin_refusal_head(row)
    if pin:
        return pin
    local = local_refusal_head(row)
    if local:
        return local
    relay_sourced = (row.get("class_source") in ("relay_header", "relay_stream", "relay_probe")
                     or bool(row.get("relay_synthetic")))
    cause = _cause_phrase(row)
    if (cause in ("relay unavailable", "relay quota exhausted", "relay transport unavailable", PLAN_LIMIT_CAUSE)
            or (cause == "relay busy" and cls in ("quota_model", "quota_seat"))):
        return cause
    bcode = _bridge_code(row)
    if bcode:
        # The bridge's machine code names what happened; the status-derived
        # label (a 409 -> "bad request") does not (t_5d79bfea).
        from agent.fallback_capability import bridge_code_entry

        entry = bridge_code_entry(bcode)
        if entry.head:
            return entry.head
        # No head of its own: the label is the rider's cause, from the same
        # table row ("connection issue" over "relay box at session capacity",
        # t_94a2b0e4).
        if entry.cause:
            return entry.cause
    if (cause == UNCLASSIFIED_CAUSE and (row.get("reason") or row.get("display_reason"))
            and FLOOR_CAUSE in cause_rider_with_floors(row)[1]):
        # One rule (t_ee4cff33): when the detail line falls to the unclassified
        # floor, the label says so too, whatever the runtime reason. A label
        # read off the status or exception alone ("provider overloaded" for any
        # 503, "corrupt response", "connection issue") is a claim the detail
        # does not back (t_b163e2e6). A row whose reason is its only class (no
        # error evidence) gets that class in the detail as well
        # (_reason_only_cause), so it never reaches this floor. No reason at
        # all: the label stays bare (no claim), as before.
        return UNCLASSIFIED_CAUSE
    windowed = (_window_cause(row, str(row.get("err_head") or "").lower())
                if cls in ("quota_model", "quota_seat", "rate_upstream") else None)
    if cls == NO_FIRST_BYTE_BUDGET_CLASS:
        # A cut with no prior error in the block (a recorded error renders from
        # its own class): a timer ended a silent wait, it saw no "stall".
        return BUDGET_CUT_HEAD
    if cls == INVALID_RESPONSE_CLASS:
        # t_6eddafcd: say what came back, and that the relay already retried.
        fl = row.get("floor") if isinstance(row.get("floor"), Mapping) else {}
        if fl.get("content_blocks") == 0:
            if fl.get("relay_retry") == "gave_up":
                n = len(fl.get("relay_attempts") or ())
                head = _empty_reply_head(fl)
                return f"{head} ×{n}" if n else f"{head}, relay retried"
            return "empty reply"
        return None
    if cls == "conn" and _cause_phrase(row) == SEAT_TIMEOUT_CAUSE:
        return SEAT_TIMEOUT_CAUSE
    if cls == "conn" and _cause_phrase(row) == RELAY_DEADLINE_CAUSE:
        return "relay deadline"
    if cls == "pool_pressure" and _cause_phrase(row) == RELAY_DRAIN_CAUSE:
        return FAILOVER_PHRASES[FailoverReason.relay_draining]
    if cls == "pool_pressure" and _cause_phrase(row).startswith(SESSION_DEMOTED_CAUSE):
        return "session demoted"
    if cls == "pool_pressure" and _fable_cap_busy(row) is not None:
        return FABLE_CAP_HEAD
    fa = row.get("fable_allowance")
    if windowed and not (isinstance(fa, Mapping) and isinstance(fa.get("exhausted"), int)
                         and fa["exhausted"] > 0):
        # The response named the quota window (relay or Anthropic headers): the
        # label says which limit, never a windowless "rate limit" (t_94a2b0e4).
        return windowed
    if (cls in ("quota_model", "quota_seat") and row.get("reason") == "billing"
            and _cause_phrase(row) != EXTRA_USAGE_EXHAUSTED_CAUSE):
        # A quota wall with no reset in its text ("monthly usage limit for this
        # billing cycle") is ``billing`` to the classifier but quota to the
        # ledger: the head names the quota the rider names, not "credit
        # exhausted" (t_a3b7bc23).
        return _relay_quota_head(row)
    if cls == "conn" and (relay_sourced or row.get("reason") == "timeout") and never_connected(row):
        return CONNECT_FAILED
    if not relay_sourced:
        return None
    if cls in ("quota_model", "quota_seat"):
        # A relay quota refusal is a spent allowance, not request-rate
        # limiting: never "rate limit" (t_d6227140).
        return _relay_quota_head(row)
    if cls == "pool_pressure":
        # The label is the rider's own cause ("relay busy" over the seat's own,
        # t_94a2b0e4); "relay busy" stays the generic one.
        cause = _cause_phrase(row)
        return "relay busy" if cause == "pool at capacity" else cause
    return CLASS_PHRASES["conn"] if cls == "conn" else None


# Every fixed label ``head_label_override`` and ``_provider_cause`` can give beside those of the error-code
# tables and ``route_reasons``. The note the model reads may carry these; a label missing here reads "unavailable".
FIXED_LABELS = frozenset({
    DOOR_DRILL_HEAD, FABLE_CAP_HEAD, BUDGET_CUT_HEAD, SEAT_TIMEOUT_CAUSE, BOX_CAPACITY_CAUSE, BOX_STARTUP_CAUSE,
    PAYLOAD_TOO_LARGE_CAUSE, THIRD_PARTY_CAUSE, EXTRA_USAGE_EXHAUSTED_CAUSE, CREDITS_CAUSE, PLAN_LIMIT_CAUSE,
    *_WINDOW_WORDS.values(), *(f"Fable {w}" for w in _WINDOW_WORDS.values() if not w.startswith("Sonnet")),
    "Fable limit", "5h session limit", "account rate limit", "model quota exhausted", "seat quota exhausted",
    "model budget capped", "new account's per-minute limit", "new account's traffic limit",
    "seat set aside for maintenance", "upstream overloaded", "content policy refusal", "OAuth revoked (401)",
    "upload timed out", "empty reply", "empty tool-call reply", "connection error", "connection reset", "connect timeout",
    "incomplete read", "read timeout", "timed out"})


def _relay_quota_head(row: Mapping[str, Any]) -> str:
    """``Fable weekly limit`` when the relay stated a Fable allowance with an
    exhausted seat, or the model is Fable and the text names a weekly window;
    else ``model out of quota`` / ``seat out of quota``."""
    fa = row.get("fable_allowance")
    if isinstance(fa, Mapping) and isinstance(fa.get("exhausted"), int) and fa["exhausted"] > 0:
        return "Fable weekly limit"
    if ("fable" in str(row.get("from_model") or "").lower()
            and quota_window_from_text(row.get("err_head")) == "7d"):
        return "Fable weekly limit"
    return CLASS_PHRASES["quota_model" if row.get("trigger_class") == "quota_model" else "quota_seat"]


def _model_short(model: Optional[str]) -> str:
    m = str(model or "").lower()
    for fam in ("fable", "opus", "sonnet", "haiku"):
        if fam in m:
            return fam.capitalize()
    return str(model or "fallback")


def _mins(seconds: Optional[float]) -> str:
    return "?" if seconds is None else f"{max(0, int(round(float(seconds) / 60)))}m"


def format_recovery_rider(row: Mapping[str, Any], *, seat_names: bool = True) -> str:
    """Recovery rider: return_branch, seat, dwell/turns and the cache
    EXPECTATION (never a claim; the outcome is back-filled, not announced)."""
    row = _banner_seats(row)
    branch = row.get("return_branch")
    # "sub" is relay-pool vocabulary. A primary with no seat concept (cpa/Kimi,
    # openai-codex, openrouter, xai ...) gets NO seat clause at all; a relay
    # primary whose seat is genuinely unknown says so in words (t_246ce7d6:
    # never a bare "?"). Ace 2026-09-28: "sub ?" on a Kimi return was confusing.
    seat = row.get("seat")
    if seat and not seat_names:
        seat = "a sub"
    if seat:
        on_seat = f" on {seat}"
    elif _plain_provider({"from_provider": row.get("to_provider")}):
        on_seat = ""
    else:
        on_seat = " on sub unknown"
    dwell = f"after {_mins(row.get('dwell_s'))} / {int(row.get('dwell_turns') or 0)} turns on {_model_short(row.get('from_model'))}"
    since = row.get("since_primary_call_s")
    warm = row.get("expected_warm")
    expect = "saved context likely still cached" if warm else "saved context must be read again"
    if branch == "warm_seat":
        return f"primary eligible{on_seat}, last call {_mins(since)} ago ({expect}), {dwell}"
    if branch == "fallback_cold":
        return (f"fallback idle {_mins(row.get('fallback_idle_s'))}; both caches cold, one full "
                f"cache write ({expect}){on_seat}, {dwell}")
    if branch == "compaction":
        return (f"compaction rewrote the prefix; both caches cold, one full cache write "
                f"({expect}){on_seat}, {dwell}")
    if branch == "cap_expiry":
        return (f"primary warm copy expired; one full cache write ({expect}){on_seat}, {dwell}")
    if branch == "fallback_failed":
        return (f"fallback failed ({row.get('trigger_class') or 'quota'}), primary eligible"
                f"{on_seat} ({expect}), {dwell}")
    if branch == TRANSIENT_BRANCH:
        cause = ("no first byte" if row.get("trigger_class") == NO_FIRST_BYTE_BUDGET_CLASS
                 else "connection")
        return f"cause was transient ({cause}); retrying primary ({expect}), {dwell}"
    if branch == USER_ROUTE_BRANCH:
        return f"cleared by /model ({expect}), {dwell}"
    if branch == PIN_COOLDOWN_BRANCH:
        what = "capacity" if row.get("trigger_class") == "pool_pressure" else "quota"
        return f"pinned seat's {what} cooldown passed; retrying primary ({expect}), {dwell}"
    if branch == CREDIT_COOLDOWN_BRANCH:
        return f"credit lane cooldown passed; retrying primary ({expect}), {dwell}"
    if branch == DUET_COOLDOWN_BRANCH:
        return f"Duet refusal cooldown passed; retrying primary ({expect}), {dwell}"
    return f"branch ?{on_seat} ({expect}), {dwell}"


def recovery_row(state: StickyState, decision: Decision, now: float, *,
                 live_session_id: Optional[str] = None) -> Dict[str, Any]:
    """Ledger-row dict for a return (feeds both the ledger and the rider)."""
    since = None if state.last_primary_call_epoch is None else now - state.last_primary_call_epoch
    last_fb = state.last_fallback_call_epoch or state.entered_at
    return {
        "kind": "recovery",
        "from_provider": state.fallback_provider, "from_model": state.fallback_model,
        "to_provider": state.primary_provider, "to_model": state.primary_model,
        "return_branch": decision.branch,
        "seat": state.last_primary_seat,
        "since_primary_call_s": since,
        "expected_warm": bool(since is not None and since < WARM_SEAT_MAX_AGE_S
                              and decision.branch in ("warm_seat", "fallback_failed")),
        "fallback_idle_s": None if last_fb is None else now - last_fb,
        "dwell_s": None if state.entered_at is None else now - state.entered_at,
        "dwell_turns": state.turns_on_fallback,
        "sticky_until_epoch": state.until_epoch,
        "trigger_class": state.cls,
        "gate_bound_expires_in_s": decision.gate_bound_expires_in_s,
        "session_id": live_session_id,
        **(decision.warm or {}),
    }
