"""The adapter's own account of who sent an inbound message (t_118d31b1).

A Telegram user turn's ``display_metadata`` carries ``inbound_record``, built by the adapter from the
update itself, never from message text: ``from_id`` (the update's sender), ``chat_id``, ``message_id``,
``date`` (Telegram's server time), ``kind`` (what the message is: ``voice``, ``audio``, ``photo``, ... or
``text``), ``text`` (the raw message text or caption), ``forwarded`` (the message carries a forward origin) and
``edited``. A voice/audio message whose one clip the gateway transcribed itself also carries ``transcript`` and
``transcript_source`` (the STT provider), set by ``attach_transcript`` from the STT result, never from the
composed turn text (t_239103a9). A batch that absorbed a second message is ``merged``: it is no
longer one message. Readers (hermes-home ``scripts/shopper-codex/chat_gate.py``, Amazon chat-buy
approvals) treat a row without the record, or with ``forwarded``/``edited``/``merged`` set, as no proof.
Internal (self-injected) events never carry one. A message steered into a running turn keeps its record on
the steer row the agent writes (``steer_display_metadata``, t_b8fbfc54); a row built from several steers is
``merged``.
"""

from __future__ import annotations

from typing import Any

KEY = "inbound_record"
# Telegram ``Message`` media attributes, checked in order; the first one present names the record's ``kind``.
_KINDS = ("voice", "audio", "video_note", "video", "animation", "photo", "document", "sticker", "location",
          "contact", "poll")
TRANSCRIBED_KINDS = ("voice", "audio")


def telegram_record(message: Any) -> dict:
    """JSON-safe record of one Telegram ``Message``. Any field it cannot read is ``None``."""
    def ident(value: Any) -> Any:
        return str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else None

    try:
        date = float(message.date.timestamp())
    except Exception:  # noqa: BLE001 -- no readable date: the reader refuses a record without one
        date = None
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    user = getattr(message, "from_user", None)
    kind = next((k for k in _KINDS if getattr(message, k, None)), "text" if isinstance(text, str) else "other")
    forwarded = any(getattr(message, a, None) for a in ("forward_origin", "forward_date", "forward_from",
                                                       "forward_from_chat", "is_automatic_forward"))
    return {"platform": "telegram", "from_id": ident(getattr(user, "id", None)),
            "chat_id": ident(getattr(getattr(message, "chat", None), "id", None)),
            "message_id": ident(getattr(message, "message_id", None)), "date": date,
            "kind": kind, "text": text if isinstance(text, str) else None, "forwarded": bool(forwarded),
            "edited": getattr(message, "edit_date", None) is not None}


# Record fields that hold what the sender said; the gateway's inbound card mask applies to each.
_SAID = ("text", "transcript")


def redact_record(rec: Any) -> Any:
    """The record with card numbers masked in ``text``/``transcript`` ALWAYS, whatever any profile's
    ``security.mask_card_numbers_user_messages`` says: the adapter's (transport) profile is not necessarily the
    routed profile whose row persists the record, so no knob is read here. A record the mask changed is
    ``redacted`` and ``edited``: it no longer holds the sender's exact words, so it approves nothing (readers
    refuse ``edited``). Nothing to mask: the record is returned unchanged."""
    if not isinstance(rec, dict) or not any(isinstance(rec.get(k), str) for k in _SAID):
        return rec
    from agent.redact_cards import mask_card_numbers
    out = dict(rec)
    for key in _SAID:
        value = rec.get(key)
        if isinstance(value, str):
            out[key] = mask_card_numbers(value, json_quoting=False)
    if all(out.get(k) == rec.get(k) for k in _SAID):
        return rec
    out["redacted"] = out["edited"] = True
    return out


def seal_normalized(rec: Any, turn_text: Any) -> Any:
    """``rec`` without the sender's words when the normalized turn text (mention/command stripping, batching) exposes
    a card number: the raw-body mask skips a number glued to a letter (``@bot:example.org4111...``), so only the
    normalized text shows it (Prism f22e8d7647df). The envelope and identity flags are kept as they are; ``text`` and
    ``transcript`` are dropped (not masked) and the record is ``redacted``/``edited``, so it approves nothing. A
    turn text that exposes nothing returns ``rec`` unchanged."""
    if not isinstance(rec, dict) or not isinstance(turn_text, str) or not turn_text:
        return rec
    from agent.redact_cards import mask_card_numbers
    if mask_card_numbers(turn_text, json_quoting=False) == turn_text:
        return rec
    out = {k: v for k, v in rec.items() if k not in _SAID}
    out["redacted"] = out["edited"] = True
    return out


def mark_merged(target: Any) -> None:
    """``target`` absorbed another message (text or media batching): its record no longer names one message.
    Rebinds a fresh ``metadata`` dict, so a shallow copy's source event keeps its own record."""
    try:  # every merge site calls this, also on Discord (no record): session_model consent reads it (t_bd8162f6)
        target.inbound_merged = True
    except Exception:
        pass
    meta = getattr(target, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if isinstance(rec, dict):
        target.metadata = {**meta, KEY: {**rec, "merged": True}}


def attach_transcript(event: Any, audio_paths: Any, clips: Any) -> None:
    """Record the gateway's own STT result on a voice/audio record (t_239103a9). ``clips`` is one
    ``{"path", "transcript", "provider"}`` per clip the STT step finished. Only a message with exactly one clip and
    one non-empty transcript of it gets ``transcript``; anything else (several clips, a failed or empty STT, a
    record that is not voice/audio) writes ``transcript: None``, so a re-run cannot leave a stale one behind.
    Rebinds a fresh ``metadata`` dict, as ``mark_merged`` does."""
    meta = getattr(event, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if not isinstance(rec, dict) or rec.get("kind") not in TRANSCRIBED_KINDS:
        return
    paths = list(dict.fromkeys(audio_paths or []))
    done = [c for c in clips or [] if isinstance(c, dict) and c.get("path") in paths]
    text, source = None, None
    if len(paths) == 1 and len(done) == 1:
        tx = done[0].get("transcript")
        if isinstance(tx, str) and tx.strip():
            text, source = tx, (str(done[0].get("provider")) if done[0].get("provider") else None)
    rec = {**rec, "transcript": text, "transcript_source": source}
    if rec.get("platform") == "matrix":   # t_d3f783da: a Matrix record never stores a card the turn text masked
        rec = redact_record(rec)
    event.metadata = {**meta, KEY: rec}


def attach_own_transcripts(event: Any, clips: Any) -> None:
    """Note which of the STT results (``clips``, as in ``attach_transcript``, which runs first) are the SENDER'S own
    speech, for the session_model tool's consent (t_73b5f25b). A platform with a record says it there; Discord by
    ``_sender_media_count``. Neither: None (unknown). Never in a transcript row, never logged."""
    rec = display_metadata(event).get(KEY)
    count = getattr(event, "_sender_media_count", None)
    if isinstance(rec, dict):
        own = [rec.get("transcript")]
    elif isinstance(count, int):
        media = list(getattr(event, "media_urls", None) or [])
        paths = set(media[:count]) - set(media[count:])
        own = [c.get("transcript") for c in clips or [] if c.get("path") in paths]
    else:
        event._own_transcripts = None
        return
    event._own_transcripts = tuple(tx for tx in own if isinstance(tx, str) and tx.strip())


def sender_words(event: Any) -> Any:
    """What the sender of a message with transcribed clips said in it: his own clips' transcripts, then his typed
    caption. Never a reply quote, channel backfill, attachment text or notice, or a clip he forwarded or replied
    to; '' for a forward and for a merged message with clips. None when there is nothing to say it from (no clip,
    unknown clip owner, internal event): the reader then keeps its own rule for the turn text (t_73b5f25b)."""
    if event is None or getattr(event, "internal", False):
        return None
    rec = display_metadata(event).get(KEY) or {}
    merged = getattr(event, "inbound_merged", False)
    caption = getattr(event, "_sender_caption", None)
    if rec.get("forwarded") or getattr(event, "_forwarded", False) is True:
        return caption or ""
    if (words := getattr(event, "_sender_words", None)) is not None:
        return "" if merged else words
    own = getattr(event, "_own_transcripts", None)
    if own is None:
        return None
    if merged or rec.get("merged"):
        return ""
    return "\n".join([*own, (rec.get("text") if caption is None else caption) or ""]).strip()


class SteerMetadata(dict):
    """``steer_display_metadata``'s dict plus ``said``: ``(sender id, words)`` per steer in the text, or None when
    each is plain typed text (the reader's own rule then applies). An attribute, so it is never persisted."""

    said: Any = None


def steer_said(event: Any, internal: bool) -> Any:
    """``(sender id, words)`` of a steer with a transcribed clip or a forward, for the turn it opens if unread;
    None for any other steer. '' when none of it is the sender's."""
    words = None if internal else sender_words(event)
    return None if words is None else (str(getattr(event.source, "user_id", None)), words)


def steer_words(meta: Any, source: Any) -> Any:
    """``sender_words`` of the turn a leftover steer becomes: what *source*'s user said in it."""
    said = getattr(meta, "said", None)
    if said is None:
        return None
    return "\n".join(words for sender, words in said if sender == str(getattr(source, "user_id", None)))


def followup_words(event: Any, meta: Any, source: Any) -> Any:
    """``sender_words`` of a follow-up turn: its event's, else those of the leftover steer that opens it eventless."""
    return steer_words(meta, source) if event is None else sender_words(event)


def steer_display_metadata(drained_text: Any, entries: Any) -> dict:
    """``display_metadata`` for the ONE user row a drained steer buffer becomes (t_b8fbfc54). ``entries`` are the
    gateway's provenance entries for that buffer, ``(text, internal, record)``. The row carries the record only
    when it is exactly one entry, that entry is the whole drained text and it has a record; a row built from
    several messages, or from text no entry accounts for (a steer that bypassed the gateway), carries the first
    record marked ``merged``, which approves nothing. No record on any entry: ``{}``."""
    entries = [e for e in entries or () if isinstance(e, tuple) and len(e) >= 2]
    out = SteerMetadata()
    if any(len(e) > 4 and e[4] for e in entries):   # a clip or a forward among them: only consent words count
        out.said = [e[4] or e[3][1:] for e in entries if len(e) > 4 and (e[4] or e[3])]
    recs = [e[2] for e in entries if len(e) > 2 and isinstance(e[2], dict)]
    if not recs:
        return out
    rec = dict(recs[0])
    if rec.get("platform") == "matrix":
        rec = dict(seal_normalized(rec, str(drained_text or "")))
    whole = len(entries) == 1 and str(entries[0][0]).strip() == str(drained_text or "").strip()
    if not whole:
        rec["merged"] = True
    out[KEY] = rec
    return out


def display_metadata(event: Any) -> dict:
    """``{"inbound_record": {...}}`` for a human turn whose adapter recorded one, else ``{}``. A record
    whose ``message_id`` is not the event's (a batch that moved its id to a later message) reads merged."""
    if getattr(event, "internal", False):
        return {}
    meta = getattr(event, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if not isinstance(rec, dict):
        return {}
    rec = dict(rec)
    if rec.get("platform") == "matrix":   # t_d3f783da: the persisted record never holds what the turn text masks
        rec = dict(seal_normalized(rec, getattr(event, "text", None)))
    event_id = getattr(event, "message_id", None)
    if rec.get("message_id") is not None and event_id is not None and str(event_id) != rec["message_id"]:
        rec["merged"] = True
    return {KEY: rec}
