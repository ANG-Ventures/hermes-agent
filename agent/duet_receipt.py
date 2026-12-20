"""Dollar receipts for Claude Duet turns (provider ``claude-duet``, model ``duet``) (t_2fd76742).

The duet-provider shim (ANG-Ventures/claude-pool ``duet_provider.py``) answers each turn with
``usage`` = ``len(content) // 4`` and ``prompt_tokens`` 0: an estimate, because Duet reports dollars,
not tokens. The turn's spend rides the 200 (plain and streamed) as response headers:

  x-duet-spent-usd   the turn's spend in USD (duet-box ``spentUsd``: the seat's credit used between this
                     message's send and its result); empty when the box could not decide it
  x-duet-seat / x-duet-channel / x-duet-message   the receipt identity (one Duet room per turn); the body's
                     ``id`` is ``chatcmpl-<x-duet-message>``
  x-duet-repeat: 1   a cached replay of a turn the shim already answered (same identity, same spend)

Only that exact provider/model pair is read here. Its token counts are never priced. A receipt that is
missing, malformed, zero, negative, a replay, or not bound to the response body is refused with a reason:
the call stays UNKNOWN, never $0.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

PROVIDER = "claude-duet"
MODEL = "duet"
SOURCE = "x-duet-spent-usd"
SPENT, SEAT, CHANNEL, MESSAGE, REPEAT = (
    "x-duet-spent-usd", "x-duet-seat", "x-duet-channel", "x-duet-message", "x-duet-repeat")
HEADER_NAMES = (SPENT, SEAT, CHANNEL, MESSAGE, REPEAT)
# duet-box.py CHAN_RE / MSG_RE; the seat is a lane seat name (sub-vps-14, local)
_CHAN_RE = re.compile(r"chan_[A-Za-z0-9]+")
_MSG_RE = re.compile(r"cmsg_[A-Za-z0-9]+")
_SEAT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def is_duet_provider(provider: Any) -> bool:
    return str(provider or "").strip().lower() == PROVIDER


def is_duet_route(provider: Any, model: Any) -> bool:
    """The exact pair only: provider ``claude-duet`` serving model ``duet`` (bare or namespaced)."""
    if not is_duet_provider(provider):
        return False
    m = str(model or "").strip()
    if m.startswith(PROVIDER + "/"):
        m = m[len(PROVIDER) + 1:]
    return m == MODEL


def snapshot(http_response: Any) -> dict[str, str]:
    """Copy the x-duet-* receipt headers off an httpx response (or the SDK's raw response)."""
    source = getattr(http_response, "headers", None)
    if source is None:
        return {}
    out: dict[str, str] = {}
    for name in HEADER_NAMES:
        try:
            value = source.get(name)
        except Exception:
            value = None
        if value is not None:
            out[name] = str(value)
    return out


def stamp(message: Any, headers: dict[str, str]) -> Any:
    """Keep one call's receipt headers on that call's response object."""
    if message is not None:
        try:
            setattr(message, "duet_headers", dict(headers or {}))
        except Exception:
            pass  # a frozen response type: the call is then accounted as "no_headers" (unknown)
    return message


def parse(headers: Any, response_id: Any) -> dict[str, Any]:
    """One call's receipt -> ``{ok, reason, spent_usd, seat, channel, message, repeat, source}``.

    ``spent_usd`` is a decimal string when ``ok``. ``reason`` names why a receipt is refused."""
    rec: dict[str, Any] = {"ok": False, "reason": None, "spent_usd": None, "seat": None, "channel": None,
                           "message": None, "repeat": False, "source": SOURCE}
    if not isinstance(headers, dict) or not headers:
        rec["reason"] = "no_headers"
        return rec
    seat = str(headers.get(SEAT) or "").strip()
    channel = str(headers.get(CHANNEL) or "").strip()
    message = str(headers.get(MESSAGE) or "").strip()
    rec.update(seat=seat or None, channel=channel or None, message=message or None)
    repeat = str(headers.get(REPEAT) or "").strip()
    if repeat not in ("", "1"):
        rec["reason"] = "repeat_invalid"
        return rec
    rec["repeat"] = repeat == "1"
    if not (_SEAT_RE.fullmatch(seat) and _CHAN_RE.fullmatch(channel) and _MSG_RE.fullmatch(message)):
        rec["reason"] = "identity_invalid"
        return rec
    if str(response_id or "") != "chatcmpl-" + message:
        # the headers must belong to the body they came with
        rec["reason"] = "identity_mismatch"
        return rec
    raw = str(headers.get(SPENT) or "").strip()
    if not raw:
        rec["reason"] = "spent_missing"
        return rec
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        rec["reason"] = "spent_invalid"
        return rec
    if not amount.is_finite():
        rec["reason"] = "spent_invalid"
        return rec
    if amount < 0:
        rec["reason"] = "spent_negative"
        return rec
    if amount == 0:
        # a seat credit delta of 0 cannot be told apart from a usage read that had not moved yet
        rec["reason"] = "spent_zero"
        return rec
    rec["spent_usd"] = str(amount)
    if rec["repeat"]:
        # the shim's cached answer of a turn it already answered: that turn's spend, not new spend
        rec["reason"] = "repeat"
        return rec
    rec["ok"] = True
    return rec


def receipt_for_response(response: Any, provider: Any, model: Any) -> Optional[dict[str, Any]]:
    """The call's receipt when it went out on the exact duet route, else None (other routes unchanged)."""
    if not is_duet_route(provider, model):
        return None
    return parse(getattr(response, "duet_headers", None), getattr(response, "id", None))


def price_receipt_calls(calls: list[dict]) -> tuple[Decimal, int, int]:
    """Sum the dollar receipts of a turn's duet calls -> ``(total, known_calls, unknown_calls)``.

    A receipt identity counts once: a second call with the same (seat, channel, message) and the same
    amount adds nothing; with a different amount the turn is ambiguous (unknown). A replay
    (``x-duet-repeat``) is counted only as such a duplicate of a receipt seen in this turn; alone it
    may already be counted elsewhere, so it is unknown. Any refused or absent receipt is unknown."""
    total = Decimal("0")
    known = unknown = 0
    seen: dict[tuple, Decimal] = {}
    ok, rest = [], []
    for c in calls:
        (ok if isinstance(c.get("duet_receipt"), dict) and c["duet_receipt"].get("ok") else rest).append(c)
    for call in ok:
        r = call["duet_receipt"]
        key, amount = (r["seat"], r["channel"], r["message"]), Decimal(r["spent_usd"])
        if key in seen:
            if seen[key] == amount:
                known += 1
            else:
                unknown += 1
            continue
        seen[key] = amount
        total += amount
        known += 1
    for call in rest:
        r = call.get("duet_receipt")
        if isinstance(r, dict) and r.get("reason") == "repeat" and r.get("spent_usd") is not None:
            key = (r.get("seat"), r.get("channel"), r.get("message"))
            if key in seen and seen[key] == Decimal(r["spent_usd"]):
                known += 1   # the replayed turn is already counted in this turn
                continue
        unknown += 1
    return total, known, unknown


def turn_receipts(calls: list[dict], model: Any, provider: Any) -> list[dict[str, Any]]:
    """Provenance of every duet call of a turn, for ``turns.cost_receipts_json`` (refused ones included)."""
    out = []
    for call in calls or []:
        if not isinstance(call, dict):
            continue
        if not is_duet_route(call.get("provider") or provider, call.get("model") or model):
            continue
        r = call.get("duet_receipt")
        out.append(dict(r) if isinstance(r, dict) else {"ok": False, "reason": "no_receipt", "source": SOURCE})
    return out
