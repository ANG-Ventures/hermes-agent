"""Adapter evidence for inbound_record; not an authorization decision.

Matrix has no reliable marker for a human copy/paste or a client that re-sends
content as new. Flags identify protocol signals only. Shared/unknown audio is
never speaker proof. No SDK objects or crypto material leave this module.
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any

from gateway import inbound_record

from .voice_mention import has_voice_marker


# Same shapes the shopper gate (hermes-home chat_gate.py) accepts. A room ID's server part is optional:
# room version 12 creates rooms whose ID is the create event's hash, with no ``:server``.
ROOM_ID = re.compile(r"![A-Za-z0-9_-]{1,255}(?::[A-Za-z0-9.-]+(?::[0-9]+)?)?")
EVENT_ID = re.compile(r"\$[^:\s]{1,254}(?::\S+)?")
SENDER_ID = re.compile(r"@[^:\s]+:\S+")
# origin_server_ts is integer milliseconds. Anything before Matrix existed, or later than this host's clock
# allows, is not a time we know: the record is dropped (fail closed) rather than carrying a guessed date.
MIN_TS_MS = 1_400_000_000_000          # 2014-05, before the first Matrix release
FUTURE_SKEW_S = 120                    # the shopper gate's own future tolerance


def _now() -> float:
    """This module's clock (a seam tests pin without touching the shared ``time`` module)."""
    return time.time()


def original_ts_seconds(stamp: Any, now: float | None = None) -> float | None:
    """The event's own ``origin_server_ts`` in seconds, or None when it is missing, not an int (bool and float
    included: an SDK event always carries an int), seconds-scaled, pre-Matrix or in the future."""
    if type(stamp) is not int or not MIN_TS_MS <= stamp < 2**53:
        return None
    now = _now() if now is None else now
    if stamp / 1000 > now + FUTURE_SKEW_S:
        return None
    return stamp / 1000


def _trust(event: Any, pending: bool) -> tuple[bool, bool, bool]:
    # mautrix 0.21.1 decrypt_megolm_event checks room and device keys and
    # stamps the top-level extension. A raw JSON integer compares equal to
    # TrustState (IntEnum); accept only the actual SDK singleton, never ==.
    if not pending:
        return False, False, False
    try:
        from mautrix.client import SyncStream
        from mautrix.types import MessageEvent, TrustState

        if (not isinstance(event, MessageEvent)
                or event.source != (SyncStream.JOINED_ROOM | SyncStream.TIMELINE)):
            return False, False, False
        proof = event.get("mautrix")
        if not isinstance(proof, dict) or proof.get("was_encrypted") is not True:
            return False, False, False
        state = proof.get("trust_state")
        if type(state) is not TrustState:
            return False, False, False
        forwarded = proof.get("forwarded_keys") is not False
        verified = state is TrustState.VERIFIED or state is TrustState.CROSS_SIGNED_TRUSTED
        return True, verified and not forwarded, forwarded
    except (ImportError, AttributeError, TypeError, KeyError):
        return False, False, False


_REPLY_HTML = re.compile(r"\A\s*<mx-reply>.*?</mx-reply>", re.DOTALL | re.IGNORECASE)
_QUOTE_TAG = re.compile(r"<(?:blockquote|mx-reply)", re.IGNORECASE)
_LINE_TAG = re.compile(r"<(?:br|hr|/?(?:p|div|li|[uo]l|pre|tr|h\d))\b[^<>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^<>]*>")


def is_forwarded(content: dict) -> bool:
    """The event's own content says it is a forward (any client's marker: content can veto, never attest)."""
    return any("forward" in str(k).lower() for k in content)


def forwarded_or_unread(event: Any, pending: bool) -> bool:
    """For an event with no record: the SDK marked it forwarded, or its marks cannot be read."""
    return _trust(event, pending)[::2] != (True, False)


def typed_text(content: dict, text: str, strip_mention: Any = str) -> str | None:
    """*text* when the sender typed all of it, None when his words cannot be told from a quote's: the HTML marks one
    outside the leading reply fallback, or a reply's body has one and the HTML no fallback. Beside the fallback, the
    last lines of *text*: exactly those the HTML has after it (it never adds a line), and none with a ``>``."""
    html = content.get("formatted_body")
    own, fallback = _REPLY_HTML.subn("", html) if isinstance(html, str) else ("", 0)
    quote = _QUOTE_TAG.search(own) or (not fallback and content["body"].lstrip().startswith(">")
                                       and "m.in_reply_to" in (content.get("m.relates_to") or {}))
    if not text or not (quote or fallback):
        return text
    his, kept = ([line for raw in words.splitlines() if (line := strip_mention(" ".join(raw.split())))] for words in (
        html_lib.unescape(_TAG.sub("", _LINE_TAG.sub("\n", own))), inbound_record.own_text(text)))
    return "\n".join(his) if not quote and his and his == kept[-len(his):] and ">" not in "".join(his) else None


def media_caption(content: dict, text: str, strip_mention: Any = str) -> str | None:
    """``typed_text`` of a media event's body as the turn shows it (*text*), "" without a caption: a body is one only
    beside a different ``filename`` (MSC2530); alone it is the file's name, whatever it looks like."""
    name = content.get("filename")
    captioned = name and isinstance(name, str) and name not in (content.get("body"), text)
    return typed_text(content, text, strip_mention) if captioned else ""


def matrix_record(event: Any, content: dict, *, pending: bool, now: float | None = None) -> dict | None:
    """Snapshot original envelope and SDK body before mention/command normalization."""
    sender = getattr(event, "sender", None)
    room = getattr(event, "room_id", None)
    eid = getattr(event, "event_id", None)
    stamp = getattr(event, "timestamp", None)
    date = original_ts_seconds(stamp, now)
    if not (isinstance(sender, str) and SENDER_ID.fullmatch(sender)
            and isinstance(room, str) and ROOM_ID.fullmatch(room)
            and isinstance(eid, str) and EVENT_ID.fullmatch(eid)
            and date is not None):
        return None
    encrypted, device, forwarded_keys = _trust(event, pending)
    relation = content.get("m.relates_to", {})
    if not isinstance(relation, dict):
        return None
    edited = relation.get("rel_type") == "m.replace" or "m.new_content" in content
    text = content.get("body")
    if not isinstance(text, str):
        return None
    # Conservative: unknown relations, rich quotations and reply fallbacks
    # cannot serve as plain standalone text. Content can veto but never attest.
    quoted = (bool(relation) or "m.in_reply_to" in content or "formatted_body" in content
              or any(line.lstrip().startswith(">") for line in text.splitlines()))
    forwarded = forwarded_keys or is_forwarded(content)
    msgtype = content.get("msgtype")
    kind = "text" if msgtype == "m.text" else "other"
    if msgtype == "m.audio":
        kind = "voice" if has_voice_marker(content) else "audio"
    # Card numbers are masked here whatever any profile's knob says: a shared bot's transport profile is not the
    # routed profile whose row stores this record. A masked record is redacted/edited and approves nothing.
    # A reply (``quoted``) is never contextual evidence: in E2EE the relation is cleartext and the SDK merges it
    # into the decrypted content, so the parent cannot be bound to the sender's words. No parent lookup is made.
    return inbound_record.redact_record({
        "platform": "matrix", "sender_id": sender, "room_id": room, "event_id": eid,
        "from_id": sender, "chat_id": room, "message_id": eid, "date": date,
        "verified_sender": device, "encrypted": encrypted, "device_verified": device,
        "forwarded": forwarded, "edited": edited, "quoted": quoted,
        "shared_voice": msgtype == "m.audio", "kind": kind, "text": text,
    })
