"""One cause record per failover; a timer never becomes the cause (t_94a2b0e4).

Spec: ``plans/2026-10-18_fallback-announce-truth-SPEC.md`` §F1/§F2. On 2026-10-18
15:45 sub-vps-10 answered claude-alr with a 429 (Fable five_hour rejected). The
harness slept the 600 s Retry-After on the same lane, the no-first-byte wall
budget then cut the retry, and the banner was rendered from the CUT:
"pool sub stalled mid-turn ... no first byte in 614 s ... seat unknown — cut
before headers". Every claim was false. 45 of the 64 ``no_first_byte_budget``
rows of the 14 days before had the same shape.

The mechanism: ``fallback_events.stash_api_error`` keeps only the LATEST failing
call, so the timer's exception overwrote the 429, its headers (seat, route id)
and its class. This module keeps two things for the attempt block (the errors
on one lane between a served call, a failover and a turn start):

* :class:`FailoverCause`: captured at the FIRST provider error of the block and
  never overwritten by a later one. When the block ends on a harness timer
  (:data:`TIMER_EXCS`), the failover row is classified and rendered from it, and
  the wait is stated as a wait.
* the carry: the last relay attribution seen in the block (seat, route id, quota
  window), stamped on EVERY failover row, timer-ended ones included.

State lives on the agent (``_failover_cause``, ``_failover_carry``). Every
function here never raises.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional

import hermes_time
from agent.route_reasons import (
    LABEL_PHRASES, LOCAL_REFUSAL_NOTE, MODEL_OUT, MODEL_OUT_NOTE, SCOPE_NOTES, UNEXPLAINED, USAGE_OUT, refusal_phrase)

logger = logging.getLogger(__name__)

# Harness timers: they end a wait, they are never its cause.
TIMER_EXCS = frozenset({"FallbackWallBudgetExceeded"})

_SEAT_UNSTATED = frozenset(("", "unknown", "none"))
_ROUTE_HEADERS = ("x-pool-route-id", "x-relay-route-id")
# x-relay-quota-window (claude-pool, spec §F3) and the Anthropic unified claim.
_WINDOW_NAMES = {
    "five_hour": "5h", "5h": "5h",
    "seven_day": "7d", "7d": "7d",
    "seven_day_overage_included": "7d_oi", "7d_oi": "7d_oi",
    "seven_day_sonnet": "7d_sonnet", "7d_sonnet": "7d_sonnet",
}
_UNIFIED_STATUS = (("5h", "anthropic-ratelimit-unified-5h-status"),
                   ("7d", "anthropic-ratelimit-unified-7d-status"),
                   ("7d_oi", "anthropic-ratelimit-unified-7d_oi-status"),
                   ("7d_sonnet", "anthropic-ratelimit-unified-7d_sonnet-status"))


@dataclass
class FailoverCause:
    """The first provider error of an attempt block.

    ``evidence`` is that error's ``_pending_fallback_error`` dict, so the ledger
    classifies and renders it exactly as it would have had nothing overwritten it.
    ``slept_s`` counts the retry sleeps taken on the lane after it."""

    evidence: Dict[str, Any]
    reason: Optional[str]
    trigger_class: Optional[str]
    relay_class: Optional[str]
    http_status: Optional[int]
    seat: Optional[str]
    route_id: Optional[str]
    quota_window: Optional[str]
    at: float
    at_mono: float
    lane: Optional[str]
    slept_s: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def waited_s(self, now_mono: Optional[float] = None) -> float:
        return max(0.0, (time.monotonic() if now_mono is None else now_mono) - self.at_mono)


def _lower(headers: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for k, v in (headers.items() if headers is not None else ()):
            out[str(k).lower()] = str(v)
    except Exception:  # noqa: BLE001
        pass
    return out


def quota_window(headers: Any, body: Any = None) -> Optional[str]:
    """``5h`` | ``7d`` | ``7d_oi`` | ``7d_sonnet`` the response named, else None.

    ``x-relay-quota-window`` first (the relay's own quota facts), then Anthropic's
    ``anthropic-ratelimit-unified-representative-claim``, then the first
    ``anthropic-ratelimit-unified-<w>-status: rejected``."""
    h = _lower(headers)
    for key in ("x-relay-quota-window", "anthropic-ratelimit-unified-representative-claim"):
        w = _WINDOW_NAMES.get((h.get(key) or "").strip().lower())
        if w:
            return w
    if isinstance(body, dict):
        w = _WINDOW_NAMES.get(str(body.get("relay_quota_window") or "").strip().lower())
        if w:
            return w
    for w, key in _UNIFIED_STATUS:
        if (h.get(key) or "").strip().lower() == "rejected":
            return w
    return None


def attribution(headers: Any, body: Any = None) -> Dict[str, Optional[str]]:
    """``{seat, route_id, quota_window}`` the relay stated on one response."""
    h = _lower(headers)
    seat = None
    for key in ("x-relay-seat", "x-pool-served-by"):
        v = (h.get(key) or "").strip()
        if v.lower() not in _SEAT_UNSTATED:
            seat = v
            break
    if seat is None and isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else {}
        v = str(body.get("relay_seat") or inner.get("relay_seat") or "").strip()
        if v.lower() not in _SEAT_UNSTATED:
            seat = v
    route = next((h[k].strip() for k in _ROUTE_HEADERS if (h.get(k) or "").strip()), None)
    # Anthropic's own rate-limit headers count too (t_b7884174: a direct pin's 429
    # carried the unified-* family and no x-relay-*, and the rider said "relay sent
    # no headers" with the 7d_oi reset in hand).
    answered = any(k.startswith(("x-relay-", "x-pool-", "anthropic-ratelimit-")) for k in h)
    return {"seat": seat, "route_id": route, "quota_window": quota_window(headers, body),
            "relay_answered": "1" if answered else None}


def _carry(agent: Any, attr: Dict[str, Optional[str]]) -> None:
    lane = str(getattr(agent, "provider", "") or "") or None
    carry = getattr(agent, "_failover_carry", None)
    if not isinstance(carry, dict) or carry.get("lane") != lane:
        carry = {"lane": lane}   # another lane's seat is not this lane's
    for key in ("seat", "route_id"):
        if attr.get(key) and carry.get(key) and attr[key] != carry[key]:
            # A different seat/route answered: the old one's window/route is not
            # this answer's (Prism e20f57909f40).
            carry = {"lane": lane}
            break
    for k, v in attr.items():
        if v:
            carry[k] = v
    agent._failover_carry = carry


def note_error(agent: Any, pending: Dict[str, Any], api_error: Any, raw_headers: Any) -> None:
    """Called by ``stash_api_error`` for every failing call of the block.

    Updates the carry from this call's relay headers (a timer's ``pool_headers``
    included) and captures the cause on the first non-timer error."""
    try:
        body = pending.get("body")
        _carry(agent, attribution(raw_headers, body))
        exc = pending.get("exc")
        if exc in TIMER_EXCS:
            _carry(agent, attribution(getattr(api_error, "pool_headers", None)))
            return
        # t_b0a117bd: every failing attempt of the armed no-first-byte wait is
        # remembered on the wall clock, so its notice names the cause.
        from agent.fallback_wall_budget import note_upstream_failure

        from agent.fallback_events import relay_hop_seat, relay_synthetic_error

        hop, seat = relay_hop_seat(raw_headers, body)
        note_upstream_failure(agent, status=pending.get("status"),
                              socket=pending.get("socket_cause"), exc_name=exc,
                              box=seat or attribution(raw_headers, body)["seat"], hop=hop,
                              relay_class=_stated_class(pending.get("headers"), body),
                              relay_error=relay_synthetic_error(body, pending.get("text")),
                              text=pending.get("text"))
        if isinstance(getattr(agent, "_failover_cause", None), FailoverCause) \
                and agent._failover_cause.lane == (str(getattr(agent, "provider", "") or "") or None):
            return
        from agent import fallback_events as fbe

        reason = None
        try:
            from agent.error_classifier import classify_api_error

            reason = classify_api_error(
                api_error, provider=str(getattr(agent, "provider", "") or ""),
                model=str(getattr(agent, "model", "") or "")).reason.value
        except Exception:  # noqa: BLE001
            logger.debug("failover cause: classify failed", exc_info=True)
        # Only the classifier's too-large verdict is passed through (t_fdacd530):
        # every other class keeps its evidence-only classification.
        cls, _src = fbe.classify_trigger(
            text=pending.get("text"), http_status=pending.get("status"),
            headers=pending.get("headers"), body=body, exc_name=exc,
            reason=reason if reason == fbe.PAYLOAD_TOO_LARGE_CLASS else None,
            floor=pending.get("floor"))
        attr = attribution(raw_headers, body)
        agent._failover_cause = FailoverCause(
            evidence=dict(pending), reason=reason, trigger_class=cls,
            relay_class=(pending.get("headers") or {}).get("x-relay-error-class"),
            http_status=pending.get("status"), seat=attr["seat"],
            route_id=attr["route_id"], quota_window=attr["quota_window"],
            at=time.time(), at_mono=float(pending.get("at") or time.monotonic()),
            lane=str(getattr(agent, "provider", "") or "") or None)
    except Exception:  # noqa: BLE001
        logger.debug("failover cause: note failed", exc_info=True)


def note_sleep(agent: Any, seconds: Any, now_mono: Optional[float] = None) -> None:
    """A retry sleep on the lane is about to start (Retry-After / backoff): the
    wall-budget notice reads it instead of claiming a request is in flight."""
    try:
        cause = getattr(agent, "_failover_cause", None)
        if isinstance(cause, FailoverCause) and float(seconds) > 0:
            now = time.monotonic() if now_mono is None else now_mono
            cause.extra["sleep_until"] = now + float(seconds)
            cause.extra["sleep_s"] = float(seconds)
    except Exception:  # noqa: BLE001
        pass


def note_wait(agent: Any, seconds: Any) -> None:
    """A retry sleep was taken on the lane after the cause (Retry-After / backoff)."""
    try:
        cause = getattr(agent, "_failover_cause", None)
        if isinstance(cause, FailoverCause):
            cause.extra.pop("sleep_until", None)
            if float(seconds) > 0:
                cause.slept_s += float(seconds)
    except Exception:  # noqa: BLE001
        pass


def cause_text(agent: Any, cause: "FailoverCause") -> str:
    """``Fable 5h limit on sub-vps-10 (Anthropic 429)``: the cause phrase from the
    same table the failover rider uses (``fallback_policy._cause_phrase``)."""
    from agent import fallback_policy as fp

    ev = cause.evidence or {}
    from agent.error_classifier import front_hop_cause

    door = front_hop_cause(ev.get("headers"), ev.get("body"))
    if door is not None:
        # t_ee435256: the lane door's own words, same as the fallback rider.
        return fp.door_rider({"door_cause": door, "http_status": cause.http_status})
    row = {"trigger_class": cause.trigger_class, "http_status": cause.http_status,
           "err_head": str(ev.get("text") or "")[:400], "quota_window": cause.quota_window,
           "from_provider": cause.lane, "from_model": getattr(agent, "model", None),
           "seat": cause.seat}
    text = fp._cause_phrase(row)
    if cause.seat:
        text += f" on {bounded_seat(cause.seat)}"
    if cause.http_status:
        ours = _our_hop_status(ev, cause.http_status)
        if ours:
            text += f", {ours}"
        else:
            text += f" (Anthropic {cause.http_status})" if str(cause.lane or "").startswith("claude-") \
                else f" (HTTP {cause.http_status})"
    return text


# Hops whose status is the provider's own answer; every other stated hop is ours.
_UPSTREAM_HOPS = frozenset({"bridge->upstream", "bridge→anthropic", "proxy→anthropic",
                            "cli→anthropic"})
_OUR_HOP_NAMES = {"front": "our own front server"}


def _stated_class(headers: Any, body: Any) -> Optional[str]:
    """The relay's stated error class: the header, else ``relay_error_class`` in the body
    (top level or inside ``error``). t_d1de29dd: the wait notice decides quota on it."""
    h = headers if isinstance(headers, dict) else {}
    b = body if isinstance(body, dict) else {}
    inner = b.get("error") if isinstance(b.get("error"), dict) else {}
    rc = h.get("x-relay-error-class") or b.get("relay_error_class") or inner.get("relay_error_class")
    return rc if isinstance(rc, str) and rc.strip() else None


def _bounded(value: Any, cap: int) -> str:
    """One printable line of at most ``cap`` chars (t_d1de29dd, Prism #600 d4e148ca1690):
    relay-sent hop/cause text is printed in a banner, never verbatim."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
    return text if len(text) <= cap else text[:cap - 1].rstrip() + "…"


def bounded_seat(value: Any) -> str:
    """A relay-sent seat name as printed in a banner: one printable line, at most 30
    chars (t_67969ec8, Prism #603 686796853b7c). ``sub-vps-12`` / ``local`` unchanged.
    Render-time only: the stored/compared seat (ledger row, carry) stays verbatim
    (Prism #606 1d16abfcfca0)."""
    return _bounded(value, 30)


def _our_hop_status(ev: Dict[str, Any], status: Any) -> Optional[str]:
    """``our own front server 503 (local_unavailable)`` when the relay states the status came
    from one of OUR hops (front, relay, bridge, ...), else None (t_c5cddd09: the
    lane door's canned 503 rendered "(Anthropic 503)" though Anthropic never answered)."""
    h = ev.get("headers") if isinstance(ev.get("headers"), dict) else {}
    body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
    inner = body.get("error") if isinstance(body.get("error"), dict) else {}
    hop = str(h.get("x-relay-error-hop") or body.get("relay_error_hop")
              or inner.get("relay_error_hop") or "").strip()
    if not hop or hop.lower() in _UPSTREAM_HOPS:
        return None
    why = (h.get("x-relay-error-cause") or body.get("relay_error_cause")
           or inner.get("relay_error_cause")
           or (body.get("error") if isinstance(body.get("error"), str) else None))
    name = _OUR_HOP_NAMES.get(hop.lower(), _bounded(hop.replace("->", "→"), 30))
    why = _bounded(why, 60) if why else ""
    return f"{name} {status}" + (f" ({why})" if why else "")


def wait_notice(agent: Any, now_mono: Optional[float] = None) -> Optional[str]:
    """The wall-budget notice while the lane's attempt block holds a recorded
    error (t_94a2b0e4, Ace 2026-10-18 21:16): in a retry sleep it says it is
    waiting and why; on the retry after one it says so. None when the lane has
    no recorded cause (the notice keeps its in-flight wording)."""
    cause = peek(agent)
    lane = str(getattr(agent, "provider", "") or "") or None
    if cause is None or cause.lane != lane:
        return None
    now = time.monotonic() if now_mono is None else now_mono
    why = cause_text(agent, cause)
    until = cause.extra.get("sleep_until")
    if isinstance(until, (int, float)) and until > now:
        return (f"⏳ waiting {int(round(cause.extra.get('sleep_s') or (until - now)))} s: {why}, "
                f"retrying then falling back")
    route = f"{lane or '?'}/{getattr(agent, 'model', '') or '?'}"
    from agent.fallback_events import PAYLOAD_TOO_LARGE_CLASS

    if cause.trigger_class == PAYLOAD_TOO_LARGE_CLASS:
        # t_fdacd530: the harness compacts and retries on this same route; not a fault.
        return f"⏳ {route}: {why}, compacting and retrying"
    if cause.slept_s > 0:
        return f"⏳ retrying {route} after a {int(round(cause.slept_s))} s wait: {why}"
    return f"⏳ retrying {route}: {why}"


def peek(agent: Any) -> Optional[FailoverCause]:
    cause = getattr(agent, "_failover_cause", None)
    return cause if isinstance(cause, FailoverCause) else None


def effective(pending: Optional[Dict[str, Any]], cause: Optional[FailoverCause]) -> Optional[Dict[str, Any]]:
    """The evidence a failover is classified and rendered from: the cause when the
    block ended on a harness timer, else the last failing call."""
    if isinstance(pending, dict) and pending.get("exc") in TIMER_EXCS and cause is not None:
        return cause.evidence
    return pending


def take(agent: Any) -> tuple:
    """``(cause, carry)`` of the block, cleared (consumed by a failover row)."""
    cause, carry = peek(agent), getattr(agent, "_failover_carry", None)
    clear(agent)
    return cause, (carry if isinstance(carry, dict) else {})


def clear(agent: Any) -> None:
    try:
        agent._failover_cause = None
        agent._failover_carry = None
    except Exception:  # noqa: BLE001
        pass




# ── same-cause banner collapse (t_634b4ddf) ────────────────────────────────
# 2026-10-28 20:02-20:03: one Fable turn walked dtlr -> btpr -> bpr -> alr/opus
# and posted one "Model fallback" line per hop for ONE cause (Fable weekly
# allowance capped on 25/26 seats). A pool-wide refusal repeats on every lane of
# the same pool, so its banner is held until the route settles (a first byte, a
# served call, a banner for another cause, or the turn end) and the hops of one
# cause in one turn post as ONE line naming the final route. The line itself is
# built by the announce (``_emit_fallback_announce``); this only holds it.

_HOLD_ATTR = "_fallback_banner_hold"
# Head labels that may merge, and the cause each one names. The busy remainder
# of the Fable allowance ("Fable weekly cap") and the refusal once no seat is
# left ("Fable weekly limit") are one cause; a pool-wide "relay busy" is another.
_COLLAPSE_KEYS = {"Fable weekly cap": "fable-weekly", "Fable weekly limit": "fable-weekly",
                  "relay busy": "relay-busy"}
_COLLAPSE_CLASSES = frozenset({"pool_pressure", "quota_model", "quota_seat"})


def collapse_key(row: Any, head_label: Optional[str]) -> Optional[str]:
    """The cause a failover banner may merge on, or None (post it now)."""
    try:
        if not isinstance(row, dict):
            return None
        door = row.get("door_cause")
        if isinstance(door, str):
            # t_ee435256: one lane-door episode = one line per turn, whatever the class,
            # keyed on the door (hop front) and its stated cause.
            return f"door:{door.strip().lower()}"
        if row.get("trigger_class") not in _COLLAPSE_CLASSES:
            return None
        return _COLLAPSE_KEYS.get(str(head_label or "").strip())
    except Exception:  # noqa: BLE001
        return None


def held_banner(agent: Any, key: str, from_label: str) -> Optional[Dict[str, Any]]:
    """The held banner this hop extends (same cause, same turn, its destination is
    this hop's source), else None."""
    h = getattr(agent, _HOLD_ATTR, None)
    if (isinstance(h, dict) and h.get("turn") == getattr(agent, "_current_turn_id", None)
            and h.get("key") == key and h.get("to") == from_label):
        return h
    return None


def hold_banner(agent: Any, *, msg: str, key: str, first_from: str, to_label: str,
                hops: int, label: str, rider: Optional[str]) -> None:
    """Hold ``msg`` (replacing a held banner it extends; flushing any other)."""
    try:
        h = getattr(agent, _HOLD_ATTR, None)
        if isinstance(h, dict) and hops <= 1:
            flush_banner(agent)
        setattr(agent, _HOLD_ATTR, {"turn": getattr(agent, "_current_turn_id", None),
                                    "key": key, "first_from": first_from, "to": to_label,
                                    "hops": hops, "msg": msg, "label": label,
                                    "rider": rider})
    except Exception:  # noqa: BLE001
        logger.debug("fallback banner hold failed", exc_info=True)
        _emit(agent, msg)


def flush_banner(agent: Any) -> Optional[str]:
    """Post the held banner (if any), once. Returns the text posted. Never raises."""
    try:
        h = getattr(agent, _HOLD_ATTR, None)
        if not isinstance(h, dict):
            return None
        setattr(agent, _HOLD_ATTR, None)
        _emit(agent, h["msg"])
        return h["msg"]
    except Exception:  # noqa: BLE001
        logger.debug("fallback banner flush failed", exc_info=True)
        return None


def _emit(agent: Any, msg: str) -> None:
    emit = getattr(agent, "_emit_status", None)
    if callable(emit):
        emit(msg)
    else:
        logger.warning("route-change announce has no _emit_status sink; message dropped: %s", msg)


def first_hop(prev: Any, old_provider: Optional[str], old_model: str, reason_label: Optional[str]) -> Dict[str, Any]:
    """The route a walk began on and why it was left (t_e2018056): carried over from the previous
    ``_last_fallback_event`` when this hop leaves the route that one landed on, else this hop."""
    if isinstance(prev, dict) and (prev.get("new_provider"), prev.get("new_model")) == (old_provider, old_model):
        return prev.get("first_hop") or {k: prev.get(k) for k in ("old_provider", "old_model", "reason_label")}
    return {"old_provider": old_provider, "old_model": old_model, "reason_label": reason_label}


# ── the chat's lines about its expected route (t_30f51ad8, t_446cee77) ────

# Pin refusals whose Retry-After is the relay's own reset, not a pacing hint.
_RESET_PIN_REFUSALS = frozenset({"quota_seat", "quota_model", "fable_reserved"})
_QUOTA_CLASSES = frozenset({"quota_model", "quota_seat"})


def away_fields(agent: Any, row: Any, head_label: Optional[str], from_route: tuple) -> Optional[Dict[str, Any]]:
    """Why the session left its EXPECTED route: ``{why, cause, reset_at, retry_at}`` (epoch seconds
    or None; ``cause`` is ``why`` as the note the model reads says it), kept on
    ``_last_fallback_event["away"]``. A later hop (the fallback failed too) keeps the first hop's
    answer: its own failure is not why the expected route is not answering."""
    from agent.fallback_notice import lane_name
    from agent.fallback_policy import should_arm
    from agent.fallback_wiring import primary_route

    runtime = getattr(agent, "_primary_runtime", None)
    provider, model = primary_route(agent)
    if isinstance(runtime, dict) and not should_arm(from_route, (lane_name({**runtime, "provider": provider}), model)):
        prior = getattr(agent, "_last_fallback_event", None)
        return prior.get("away") if isinstance(prior, dict) else None
    if not isinstance(row, dict):
        return {"why": head_label, "cause": _note_cause({}, head_label or ""), "reset_at": None, "retry_at": None}
    # A seat kept for Fable takes this model again at the weekly reset, not after our own bench.
    retry_at = None if row.get("pin_refusal") == "fable_reserved" else row.get("retry_at")
    why = _away_reason(row, head_label)
    return {"why": why, "cause": _note_cause(row, why), "reset_at": _stated_reset_at(row), "retry_at": retry_at}


def _away_reason(row: Dict[str, Any], head_label: Optional[str]) -> str:
    """Why, in plain words only: the refused pin's own phrase, else the 🔄 line's label. That line's detail
    (hop, seat, counts) stays on it and in the ledger; the vendor's own words are kept."""
    from agent import fallback_policy as fp

    if fp.pin_refusal_head(row):
        return fp.pin_refusal_rider(row)
    refused = refusal_phrase(row)
    if refused:
        return refused
    head = (head_label or "").partition(", resets in ")[0]
    if row.get("provider_message") and fp._plain_provider(row):
        head = fp._provider_cause(row)
    elif fp.local_refusal_head(row):
        head = fp.local_refusal_rider(row).partition(": ")[2]
    label, sep, said = head.partition("; ")  # the vendor's own words follow our label
    label = LABEL_PHRASES.get(label, label).replace(fp.UNCLASSIFIED_CAUSE, UNEXPLAINED) or UNEXPLAINED
    return f"{label}{sep}{said}"


def _note_cause(row: Dict[str, Any], why: str) -> str:
    """The chat line's ``why`` without what varies in it (a model's name, a count, the vendor's own words), so
    the model is told the same cause and ``route_identity.render_note`` can hold it to fixed phrases."""
    from agent import fallback_policy as fp

    if fp.pin_refusal_head(row) or refusal_phrase(row):
        return refusal_phrase(row) or fp.PIN_REFUSED_HEAD
    if row.get("provider_message") and fp._plain_provider(row):
        return SCOPE_NOTES.get(str(row.get("provider_scope") or "")) or why.partition("; ")[0]
    if fp.local_refusal_head(row):
        return LOCAL_REFUSAL_NOTE
    if MODEL_OUT in why:
        return MODEL_OUT_NOTE
    label, _, window = why.partition(" · ")
    if label.endswith(USAGE_OUT):
        return fp.window_words(window.split(" ")[0]) or label
    return re.sub(r" ×\d+$|, relay retried$", "", label)


def _stated_reset_at(row: Dict[str, Any]) -> Optional[float]:
    """When the provider or relay said the limit resets, else None. A Retry-After counts only where the
    relay sends its own reset in it; everywhere else it paces retries. A reset beside a failure that is
    no limit (an overload that also carries rate-limit headers) says nothing about the return."""
    ts = float(row.get("ts") or time.time())
    quota = row.get("trigger_class") in _QUOTA_CLASSES
    stated = not row.get("reset_is_retry_hint") and (
        quota or row.get("trigger_class") == "rate_upstream" or row.get("http_status") in (402, 429))
    after = row.get("next_seat_in_s") or (row.get("stated_reset_s") if stated else None)
    if not after and (row.get("relay_states_reset") or row.get("pin_refusal") in _RESET_PIN_REFUSALS):
        after = row.get("retry_after_s")
    if after:
        return ts + float(after)
    allowance = row.get("fable_allowance")
    if quota and isinstance(allowance, dict) and allowance.get("earliest_reset"):
        return float(allowance["earliest_reset"])
    reset = row.get("quota_reset_at") if stated else None
    return float(reset) if isinstance(reset, (int, float)) and not isinstance(reset, bool) else None


def return_time(away: Any, now: float) -> Optional[float]:
    """The earliest moment the expected route can answer again, or None when nobody said."""
    away = away if isinstance(away, dict) else {}
    ahead = [t for t in (away.get("reset_at"), away.get("retry_at")) if t and t > now]
    return max(ahead) if ahead else None


def _return_words(away: Any, now: float) -> str:
    """A stated reset is a fact; our own cooldown only says when the route is tried again."""
    at = return_time(away, now)
    if at is None:
        return "back when it is available"
    when = datetime.fromtimestamp(at, hermes_time.get_timezone()).astimezone(hermes_time.get_timezone())
    clock = hermes_time.safe_strftime(when, "%a %H:%M %Z" if at - now < 6 * 86400 else "%a %b %d %H:%M %Z").strip()
    return f"its limit resets {clock}" if at == away["reset_at"] else f"next try after {clock}"


def away_reason_text(away: Any, now: float) -> str:
    """``<why>; next try after Thu 14:32 PST``."""
    why = (away.get("why") if isinstance(away, dict) else None) or "the reason was not recorded"
    return f"{why}; {_return_words(away, now)}"


def away_line(live: str, expected: str, away: Any, now: float, *, still: bool = False) -> str:
    """``⚠️ replying on B, not A — <why>; next try after Thu 14:32 PST``."""
    return f"⚠️ {'still ' if still else ''}replying on {live}, not {expected} — {away_reason_text(away, now)}"
