"""Adapter evidence for inbound_record; not an authorization decision.

Matrix has no reliable marker for a human copy/paste or a client that re-sends
content as new. Flags identify protocol signals only. Shared/unknown audio is
never speaker proof. No SDK objects or crypto material leave this module.
"""
from __future__ import annotations

import asyncio
import hashlib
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


def original_ts_seconds(stamp: Any, now: float | None = None) -> float | None:
    """The event's own ``origin_server_ts`` in seconds, or None when it is missing, not an int (bool and float
    included: an SDK event always carries an int), seconds-scaled, pre-Matrix or in the future."""
    if type(stamp) is not int or not MIN_TS_MS <= stamp < 2**53:
        return None
    now = time.time() if now is None else now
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
    forwarded = forwarded_keys or any("forward" in str(k).lower() for k in content)
    msgtype = content.get("msgtype")
    kind = "text" if msgtype == "m.text" else "other"
    if msgtype == "m.audio":
        kind = "voice" if has_voice_marker(content) else "audio"
    # The gateway's inbound card mask (when on) runs on the turn text; the record gets the same mask and a
    # masked record is redacted/edited, so it is stored without the card and approves nothing.
    return inbound_record.redact_record({
        "platform": "matrix", "sender_id": sender, "room_id": room, "event_id": eid,
        "from_id": sender, "chat_id": room, "message_id": eid, "date": date,
        "verified_sender": device, "encrypted": encrypted, "device_verified": device,
        "forwarded": forwarded, "edited": edited, "quoted": quoted,
        "shared_voice": msgtype == "m.audio", "kind": kind, "text": text,
    })


# ---------------------------------------------------------------- direct reply evidence (t_d3f783da)
# The ONE quoted shape this module attests: a standalone "please buy it" sent as a plain Matrix reply to the
# adapter's own (Apollo's) message. The record keeps ``quoted: True``; the attestation lives in its own typed
# ``reply_evidence`` block plus ``reply_text`` (the reply with the client fallback removed). The parent is read
# back from the homeserver by room + event id and decrypted here; the client's fallback quote is never trusted.
REPLY_SCHEMA = "matrix-reply-evidence-v1"
STANDALONE_BUY = "please buy it"
REPLY_FETCH_TIMEOUT_S = 10.0
_MX_REPLY = re.compile(r"\A<mx-reply>(?:(?!</?mx-reply>).)*</mx-reply>", re.S)


def reply_parent_id(content: dict) -> str | None:
    """The event id of a plain reply relation, exactly ``{"m.in_reply_to": {"event_id": X}}``; None for
    anything else (thread, edit, annotation, extra keys, malformed)."""
    rel = content.get("m.relates_to")
    if not isinstance(rel, dict) or set(rel) != {"m.in_reply_to"}:
        return None
    inner = rel["m.in_reply_to"]
    if not isinstance(inner, dict) or set(inner) != {"event_id"}:
        return None
    eid = inner["event_id"]
    return eid if isinstance(eid, str) and EVENT_ID.fullmatch(eid) else None


def _strip_plain_fallback(body: str, parent_sender: str) -> str | None:
    """Body without the spec reply fallback (``> <@sender> ...`` lines then one blank line). The fallback must
    name ``parent_sender``; a quote that is not a well-formed fallback is a concern: None."""
    if not body.startswith(">"):
        return body
    lines = body.split("\n")
    if not lines[0].startswith(f"> <{parent_sender}> "):
        return None
    i = 0
    while i < len(lines) and (lines[i].startswith("> ") or lines[i] == ">"):
        i += 1
    if i >= len(lines) or lines[i] != "":
        return None
    return "\n".join(lines[i + 1:])


def isolated_reply_text(content: dict, parent_sender: str) -> str | None:
    """``STANDALONE_BUY`` when the reply's own words (fallback removed, plain and HTML agreeing) are exactly
    "please buy it" (case, surrounding space and one closing . or ! folded); None otherwise."""
    body = content.get("body")
    if content.get("msgtype") != "m.text" or not isinstance(body, str):
        return None
    if set(content) - {"msgtype", "body", "format", "formatted_body", "m.relates_to", "m.mentions"}:
        return None
    own = _strip_plain_fallback(body, parent_sender)
    if own is None or any(line.lstrip().startswith(">") for line in own.split("\n")):
        return None
    if "formatted_body" in content or "format" in content:
        html = content.get("formatted_body")
        if content.get("format") != "org.matrix.custom.html" or not isinstance(html, str):
            return None
        html = _MX_REPLY.sub("", html, count=1)
        if html.strip() != own.strip():   # any markup, second quote or divergent text: not standalone
            return None
    norm = " ".join(own.split()).lower()
    if norm[-1:] in (".", "!"):
        norm = norm[:-1]
    return STANDALONE_BUY if norm == STANDALONE_BUY else None


def _parent_proof(evt: Any, room_id: str, parent_id: str, self_id: str, reply_ts: float,
                  now: float | None) -> dict | None:
    """Checks on the DECRYPTED parent: identity, SDK trust, one plain message, chronology, unmasked text."""
    from mautrix.types import MessageEvent, TrustState

    if (not isinstance(evt, MessageEvent) or str(evt.room_id) != room_id or str(evt.event_id) != parent_id
            or str(evt.sender) != self_id):
        return None
    proof = evt.get("mautrix")
    if (not isinstance(proof, dict) or proof.get("was_encrypted") is not True
            or proof.get("forwarded_keys") is not False or type(proof.get("trust_state")) is not TrustState
            or proof["trust_state"] not in (TrustState.VERIFIED, TrustState.CROSS_SIGNED_TRUSTED)):
        return None
    content = evt.content.serialize() if hasattr(evt.content, "serialize") else None
    if not isinstance(content, dict) or content.get("msgtype") not in ("m.text", "m.notice"):
        return None
    if "m.new_content" in content or any("forward" in str(k).lower() for k in content):
        return None
    rel = content.get("m.relates_to")
    if rel not in (None, {}) and reply_parent_id(content) is None:
        return None   # thread, edit or any other relation: which message is "it" is no longer one event
    text = content.get("body")
    if not isinstance(text, str) or not text.strip() or any(
            line.lstrip().startswith(">") for line in text.split("\n")):
        return None
    date = original_ts_seconds(getattr(evt, "timestamp", None), now)
    if date is None or not date < reply_ts:
        return None
    from agent.redact_cards import mask_user_message_content
    if mask_user_message_content(text) != text:
        return None   # the gateway masks this text; never store or attest the unmasked original
    return {"schema": REPLY_SCHEMA, "verified": True, "source": "server", "relation": "m.in_reply_to",
            "event_id": parent_id, "room_id": room_id, "sender_id": self_id, "date": date, "text": text,
            "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "encrypted": True,
            "device_verified": True, "forwarded_keys": False, "edited": False, "redacted": False}


async def _unedited_on_server(client: Any, room_id: str, parent_id: str, body: dict) -> bool:
    """No redaction and no ``m.replace`` relation, per the server's raw ``unsigned`` block (the SDK's parsed
    ``unsigned`` drops both) AND the relations API."""
    from mautrix.api import Method, Path

    unsigned = body.get("unsigned", {})
    if not isinstance(unsigned, dict) or "redacted_because" in unsigned or "redacted_by" in unsigned:
        return False
    bundled = unsigned.get("m.relations", {})
    if not isinstance(bundled, dict) or "m.replace" in bundled:
        return False
    edits = await client.api.request(Method.GET, Path.v1.rooms[room_id].relations[parent_id]["m.replace"])
    return isinstance(edits, dict) and edits.get("chunk") == [] and not edits.get("next_batch")


async def verified_reply(client: Any, record: dict | None, content: dict, *, now: float | None = None) -> dict | None:
    """``{"reply_text", "reply_evidence"}`` for a standalone "please buy it" reply to the adapter's own message,
    or None. Only an already device-verified, unedited, unforwarded encrypted text record is considered; the
    parent is fetched by room + event id with the adapter's session and decrypted with its own Olm machine."""
    try:
        self_id = str(getattr(client, "mxid", "") or "")
        crypto = getattr(client, "crypto", None)
        if (not isinstance(record, dict) or not SENDER_ID.fullmatch(self_id) or crypto is None
                or record.get("kind") != "text" or record.get("sender_id") == self_id
                or any(record.get(k) is not True for k in ("verified_sender", "encrypted", "device_verified"))
                or any(record.get(k, False) is not False for k in ("forwarded", "edited", "redacted", "merged"))):
            return None
        parent_id = reply_parent_id(content)
        if parent_id is None or parent_id == record.get("event_id"):
            return None
        reply_text = isolated_reply_text(content, self_id)
        if reply_text is None:
            return None
        room_id = record["room_id"]
        from mautrix.api import Method, Path
        from mautrix.types import EncryptedEvent, Event

        async def _fetch() -> dict | None:
            body = await client.api.request(Method.GET, Path.v3.rooms[room_id].event[parent_id])
            if not isinstance(body, dict):
                return None
            raw = Event.deserialize(body)
            if (not isinstance(raw, EncryptedEvent) or str(raw.room_id) != room_id
                    or str(raw.event_id) != parent_id or str(raw.sender) != self_id):
                return None
            if not await _unedited_on_server(client, room_id, parent_id, body):
                return None
            return _parent_proof(await crypto.decrypt_megolm_event(raw), room_id, parent_id, self_id,
                                 float(record["date"]), now)

        evidence = await asyncio.wait_for(_fetch(), REPLY_FETCH_TIMEOUT_S)
    except Exception:  # noqa: BLE001 -- network, decryption, SDK shape: no evidence, never a guess
        return None
    return {"reply_text": reply_text, "reply_evidence": evidence} if evidence else None
