"""Adapter evidence for inbound_record; not an authorization decision.

Matrix has no reliable marker for a human copy/paste or a client that re-sends
content as new. Flags identify protocol signals only. Shared/unknown audio is
never speaker proof. No SDK objects or crypto material leave this module.
"""
from __future__ import annotations

import re
from typing import Any

from .voice_mention import has_voice_marker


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


def matrix_record(event: Any, content: dict, *, pending: bool) -> dict | None:
    """Snapshot original envelope and SDK body before mention/command normalization."""
    sender = getattr(event, "sender", None)
    room = getattr(event, "room_id", None)
    eid = getattr(event, "event_id", None)
    stamp = getattr(event, "timestamp", None)
    if not (isinstance(sender, str) and re.fullmatch(r"@[^:\s]+:\S+", sender)
            and isinstance(room, str) and re.fullmatch(r"![^:\s]+:\S+", room)
            and isinstance(eid, str) and re.fullmatch(r"\$\S+", eid)
            and type(stamp) is int and 0 < stamp < 2**53):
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
    return {
        "platform": "matrix", "sender_id": sender, "room_id": room, "event_id": eid,
        "from_id": sender, "chat_id": room, "message_id": eid, "date": stamp / 1000,
        "verified_sender": device, "encrypted": encrypted, "device_verified": device,
        "forwarded": forwarded, "edited": edited, "quoted": quoted,
        "shared_voice": msgtype == "m.audio", "kind": kind, "text": text,
    }
