"""Dollar receipts for Claude Duet turns (provider ``claude-duet``, every model it serves) (t_2fd76742, t_6c5b3efc).

The duet-provider shim (ANG-Ventures/claude-pool ``duet_provider.py``) answers each turn with
``usage`` = ``len(content) // 4`` and ``prompt_tokens`` 0: an estimate, because Duet reports dollars,
not tokens. The turn's spend rides the 200 (plain and streamed) as response headers:

  x-duet-spent-usd   the turn's spend in USD (duet-box ``spentUsd``: the seat's credit used between this
                     message's send and its result); empty when the box could not decide it
  x-duet-spent-basis: turn   this step has no amount yet: the Duet turn is still open (its tool calls wait for us), and the
                     receipt of its last step carries what the whole turn cost (t_dc7b6a1d)
  x-duet-seat / x-duet-channel / x-duet-message   the receipt identity (one Duet room per turn); the body's
                     ``id`` is ``chatcmpl-<x-duet-message>``
  x-duet-repeat: 1   a cached replay of a turn the shim already answered (same identity, same spend)

An answer the shim streams while Duet writes it (native transport) sends its head before its message and spend are known:
the head has only the seat and channel, and the closing chunk carries the same names in ``duet_receipt`` (from_chunk).
Its serving receipt (``x-pool-route-id``, ``x-pool-served-by``) is on both, the head's seat only if named by then. The
closing chunk's seat is the one that answered: a re-ask can move the turn to another seat and room after the head left.

A native-transport amount is an estimate (owner ruling, t_14b3878d): the shim computes it from the Duet session's own
cost, so its receipt is recorded with basis ``derived`` and the ratio, and no reader may call it actual (has_derived).

Every call on that provider is read here, under any model id (duet, opus-t, fable-t, namespaced or not). Its
token counts are never priced. A receipt that is
missing, malformed, zero, negative, a replay, or not bound to the response body is refused with a reason:
the call stays UNKNOWN, never $0.

When Duet answered with a model of another family than the one asked for, the completion names it in ``served_model``
beside ``model`` (streamed: on the closing chunk, the one with the finish_reason). Absent otherwise (served_model).
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

PROVIDER = "claude-duet"
SOURCE = "x-duet-spent-usd"
SPENT, SEAT, CHANNEL, MESSAGE, REPEAT, BASIS = (
    "x-duet-spent-usd", "x-duet-seat", "x-duet-channel", "x-duet-message", "x-duet-repeat", "x-duet-spent-basis")
HEADER_NAMES = (SPENT, SEAT, CHANNEL, MESSAGE, REPEAT, BASIS)
SERVED_BY, ROUTE_ID = "x-pool-served-by", "x-pool-route-id"   # recorded from the call's pool headers, not from here
CARRIED = "carried_by_final"   # the reason of a step whose amount the turn's final receipt has
# One Duet turn spends about $1 of seat credit (shim done rows: $1.11-$1.17). A receipt above this is
# not a turn's spend, and huge values (1e1000000) overflow the turn sum and SQLite REAL.
MAX_SPENT_USD = Decimal("1000")
# Seat credit per $1 of Duet session cost: claude-pool duet_bridge.CREDIT_PER_COST. The shim sends the product only, so
# a change there must be made here too.
NATIVE_RATIO = "0.77"
# duet-box.py CHAN_RE / MSG_RE; the seat is a lane seat name (sub-vps-14, local). On the native transport the message
# is the shim's own id for the step (duet_bridge cmid_for): a UUID, or 32 hex digits (t_21b1116c)
_CHAN_RE = re.compile(r"chan_[A-Za-z0-9]+")
_MSG_RE = re.compile(r"cmsg_[A-Za-z0-9]+|[0-9a-f]{8}(-?)[0-9a-f]{4}\1[0-9a-f]{4}\1[0-9a-f]{4}\1[0-9a-f]{12}")
_SEAT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SERVED_MODEL = "served_model"
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")   # it is printed in the chat: an id, never prose


_shim_url: Optional[str] = None


def note_shim(url: str) -> None:
    """Remember the loopback shim this process dials (relay_headers), for a turn that ended without any response."""
    global _shim_url
    _shim_url = url


def shim_url() -> Optional[str]:
    return _shim_url


def has_derived(receipts: Any) -> bool:
    """Whether any amount of a turn is a native-transport estimate. ``receipts``: the turn's receipts, or their stored
    ``turns.cost_receipts_json``. Read off the message id (only the room transport has a ``cmsg_`` one), so rows
    recorded before ``basis`` existed count too."""
    if isinstance(receipts, str):
        try:
            receipts = json.loads(receipts)
        except ValueError:
            return False
    return any(isinstance(r, dict) and r.get("spent_usd") is not None
               and not str(r.get("message") or "").startswith("cmsg_") for r in receipts or [])


def is_duet_provider(provider: Any) -> bool:
    return str(provider or "").strip().lower() == PROVIDER


def is_duet_route(provider: Any) -> bool:
    """Every call on provider ``claude-duet``, whatever the model (t_6c5b3efc).

    The shim serves several ids (``duet``, ``opus-t``, ``fable-t``; ``DUET_PROVIDER_MODELS`` adds more) and
    answers every one the same way: a len//4 token estimate, dollars in ``x-duet-spent-usd``. So the route is
    the provider alone, not the provider plus a receipt header: a claude-duet call that lost its headers must
    stay UNKNOWN, and keying on the header would hand it to the token path (priced_zero or a token price)."""
    return is_duet_provider(provider)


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


def from_chunk(chunk: Any, head: Optional[dict[str, str]], pool: dict[str, str]) -> Optional[dict[str, str]]:
    """The receipt on a streamed answer's closing chunk, or None. Read only when the response's head named no message,
    so an answer has one receipt. It is this answer's when it has the attempt id of the head's pool headers (``pool``);
    when either has no id, when it names the head's seat and channel.

    Its serving seat and attempt id are put into ``pool``, over the head's. With an attempt id and no seat it says the
    seat is unknown (the shim's route row has ``none``), so the head's is dropped: a re-ask moved the turn off it."""
    late = getattr(chunk, "duet_receipt", None)
    if not isinstance(late, dict) or not head or head.get(MESSAGE):
        return None
    if late.get(ROUTE_ID) and pool.get(ROUTE_ID):
        ours = late[ROUTE_ID] == pool[ROUTE_ID]
    else:
        ours = all(late.get(name) == head.get(name) for name in (SEAT, CHANNEL))
    if not ours:
        return None
    if late.get(ROUTE_ID):
        pool.pop(SERVED_BY, None)
    pool.update({name: str(late[name]) for name in (SERVED_BY, ROUTE_ID) if late.get(name)})
    return {name: str(late[name]) for name in HEADER_NAMES if late.get(name) is not None}


def served_model(response: Any) -> Optional[str]:
    """The model the shim says answered, off a whole completion, a chunk or an assembled stream; None when it is the
    one asked for (the shim sends no field then) or not a model id."""
    raw = getattr(response, SERVED_MODEL, None) or (getattr(response, "duet_headers", None) or {}).get(SERVED_MODEL)
    return raw if isinstance(raw, str) and _MODEL_RE.fullmatch(raw) else None


def note_chunk(chunk: Any, headers: Optional[dict[str, str]]) -> None:
    """Keep a chunk's ``served_model`` with its attempt's receipt headers (None on every other provider)."""
    if headers is not None and (served := served_model(chunk)):
        headers[SERVED_MODEL] = served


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

    ``spent_usd`` is a decimal string when ``ok``. ``reason`` names why a receipt is refused. With an amount,
    ``basis`` is ``actual``, or ``derived`` with the ``ratio`` it was computed from (native transport)."""
    rec: dict[str, Any] = {"ok": False, "reason": None, "spent_usd": None, "seat": None, "channel": None,
                           "message": None, "repeat": False, "source": SOURCE, "basis": None, "ratio": None}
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
        rec["reason"] = CARRIED if str(headers.get(BASIS) or "").strip() == "turn" else "spent_missing"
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
    if amount > MAX_SPENT_USD or float(amount) == 0.0:
        # past what one turn can spend, or too small for the turn total and SQLite REAL: never stored
        rec["reason"] = "spent_out_of_range"
        return rec
    rec["spent_usd"] = str(amount)
    derived = has_derived([rec])
    rec.update(basis="derived" if derived else "actual", ratio=NATIVE_RATIO if derived else None)
    if rec["repeat"]:
        # the shim's cached answer of a turn it already answered: that turn's spend, not new spend
        rec["reason"] = "repeat"
        return rec
    rec["ok"] = True
    return rec


def receipt_for_response(response: Any, provider: Any, model: Any) -> Optional[dict[str, Any]]:
    """The call's receipt when it went out on the exact duet route, else None (other routes unchanged)."""
    if not is_duet_route(provider):
        return None
    rec = parse(getattr(response, "duet_headers", None), getattr(response, "id", None))
    if counts := session_counts(getattr(response, "usage", None)):
        rec["session"] = counts
    if served := served_model(response):
        rec[SERVED_MODEL] = served
    return rec


def session_counts(usage: Any) -> Optional[dict[str, int]]:
    """The run's real token counts, from the shim's ``usage.duet_session``; None when absent or malformed. Provenance
    for the cache audit (t_c3c8b86f): prompt_tokens has no cache split, so the ledger's cache columns read 0. Never
    priced."""
    raw = usage.get("duet_session") if isinstance(usage, dict) else getattr(usage, "duet_session", None)
    names = ("input_tokens", "cache_read_tokens", "cache_write_tokens")
    if not isinstance(raw, dict) or any(type(raw.get(n)) is not int or raw[n] < 0 for n in names):
        return None
    return {n: raw[n] for n in names}


def price_receipt_calls(calls: list[dict]) -> tuple[Decimal, int, int]:
    """Sum the dollar receipts of a turn's duet calls -> ``(total, known_calls, unknown_calls)``.

    A receipt identity counts once: a second call with the same (seat, channel, message) and the same
    amount adds nothing. When valid receipts of one identity disagree, that whole identity is unknown
    and adds nothing, whatever the call order. A replay (``x-duet-repeat``) is counted only as a
    duplicate of an undisputed receipt seen in this turn; alone it may already be counted elsewhere, so
    it is unknown. A step carried by the turn's final receipt (CARRIED) is known when a counted receipt of the same
    seat and channel follows it, and adds nothing. Any other refused or absent receipt is unknown."""
    total = Decimal("0")
    known = unknown = 0
    amounts: dict[tuple, set] = {}
    counts: dict[tuple, int] = {}
    rest = []
    for c in calls:
        r = c.get("duet_receipt")
        if isinstance(r, dict) and r.get("ok"):
            key = (r["seat"], r["channel"], r["message"])
            amounts.setdefault(key, set()).add(Decimal(r["spent_usd"]))
            counts[key] = counts.get(key, 0) + 1
        else:
            rest.append(c)
    seen: dict[tuple, Decimal] = {}
    for key, values in amounts.items():
        if len(values) == 1:
            seen[key] = next(iter(values))
            total += seen[key]
            known += counts[key]
        else:
            unknown += counts[key]   # disputed identity: none of its amounts is trusted
    carried, later = set(), set()   # the calls (by id()) a later counted receipt of their room carries
    for call in reversed(calls):
        r = call.get("duet_receipt")
        if isinstance(r, dict):
            room = (r.get("seat"), r.get("channel"))
            if r.get("ok") and (*room, r["message"]) in seen:
                later.add(room)
            elif r.get("reason") == CARRIED and room in later:
                carried.add(id(call))
    for call in rest:
        if id(call) in carried:
            known += 1
            continue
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
        if not is_duet_route(call.get("provider") or provider):
            continue
        r = call.get("duet_receipt")
        out.append(dict(r) if isinstance(r, dict) else {"ok": False, "reason": "no_receipt", "source": SOURCE})
    return out
