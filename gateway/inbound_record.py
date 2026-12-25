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

import os
import re
from typing import Any, NamedTuple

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


def mark_merged(target: Any, *others: Any) -> None:
    """``target`` absorbed ``others`` (text or media batching): its record no longer names one message, and its
    ``_said`` is that of the batch. Rebinds a fresh ``metadata`` dict, so a shallow copy's source
    event keeps its own record."""
    try:  # every merge site calls this, also on Discord (no record): session_model consent reads it (t_bd8162f6)
        target.inbound_merged = True
        parts = [getattr(e, "_said", None) for e in (target, *others)]
        if any(p is not None for p in parts):   # typed messages of one sender stay his, each its own; else none
            who = {getattr(e, "user_id", None) or getattr(getattr(e, "source", None), "user_id", None) for e in (target, *others)}
            typed = len(who) == 1 and None not in who and all(p and not any(s[1] for s in p) for p in parts)
            target._said = tuple(s for p in parts for s in p or ()) if typed else ()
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


class Said(NamedTuple):
    """What ONE message's sender said in it, for the session_model tool's consent (t_73b5f25b): the text he ``typed``
    (never a reply quote, attachment text or notice), the cache file names of his own ``clips`` (never one he replied
    to or forwarded; a name survives the move into a profile's cache) and what the gateway's STT step ``heard`` in
    them. ``MessageEvent._said`` holds one per message, written once by the adapter (``said``); ``()`` = nothing in
    the event is its sender's, None = nobody recorded it, which consent reads as ``()``. Never in a transcript row,
    never logged."""
    typed: str = ""
    clips: tuple = ()
    heard: tuple = ()


# A quoted line in typed text (``> ``). The first one may follow the bot's address and the command that lead the
# message (``@bot > ...``, ``/queue > ...``, ``/queue @bot > ...``, ``/queue edit 1 > ...``).
_ADDRESS = r"@[^\s>@]+\s*"
_LEAD = rf"\A\s*(?:{_ADDRESS})*(?:[/!]\S+\s+(?:{_ADDRESS}|(?:add|(?:edit|set)\s+\d+)\s+)*)?"
_QUOTED = re.compile(rf"(?:^[ \t]*|{_LEAD})>.*", re.MULTILINE | re.IGNORECASE)
# Discord alone: ``>>> `` quotes to the end of the message, but not inside a closed code block (a Python prompt).
_DISCORD_QUOTED = re.compile(rf"(?P<code>(?<!\\)```[\s\S]*?```)|(?:^[ \t]*|{_LEAD})>(?:>>[\s\S]*|.*)",
                             re.MULTILINE | re.IGNORECASE)


def _own_text(typed: Any, discord: bool) -> str:
    typed = typed or ""
    if discord:
        typed = _DISCORD_QUOTED.sub(lambda m: m["code"] or "", typed)
    return _QUOTED.sub("", typed)


def said(typed: Any, own_media: Any = (), *, forwarded: Any = False, discord: bool = True) -> tuple:
    """``MessageEvent._said`` of one platform message; a forward or a quoted block holds none of its sender's words.
    ``discord``: read ``>>>`` as Discord does."""
    return () if forwarded else (
        Said(_own_text(typed, discord), tuple(os.path.basename(str(p)) for p in own_media or ())),)


def heard(event: Any, clips: Any) -> None:
    """The STT step transcribed *event*'s ``clips`` (as in ``attach_transcript``): keep what was said in the sender's
    own. An event with no ``_said`` gets ``()``: nobody recorded whose clip it is, so its text is no consent."""
    by_name = {os.path.basename(str(c.get("path"))): c.get("transcript") for c in clips or [] if c.get("transcript")}
    event._said = tuple(Said(typed, tuple(own), tuple(by_name[n] for n in own if n in by_name))
                        for typed, own, _heard in getattr(event, "_said", None) or ())


def retyped(event: Any, by: Any) -> Any:
    """``_said`` of a queued *event* whose text ``/queue edit`` replaced: what the editing message *by* recorded as
    typed, if the item's own sender sent it; anyone else's edit, or one nobody recorded, leaves no typed words. The
    clips that were his own still are, each an earlier message than the edit. No consent (a merged batch, a forward)
    stays no consent, and an event nobody recorded stays unrecorded."""
    old = getattr(event, "_said", None)
    if getattr(event, "inbound_merged", False) or not old:
        return old and ()
    his = by is not None and by.sender_id() and str(by.sender_id()) == str(event.sender_id())
    return (*(Said("", part[1], part[2]) for part in old if part[1]), Said("\n".join(sender_words(by)) if his else ""))


def sender_words(event: Any) -> tuple:
    """The one reader of ``_said``: the sender's own words in each message of *event*, in order. ``()`` when none are
    his (a forward, a merged batch, an internal turn) and when nobody recorded them (t_21e40b88): an adapter or a
    constructor that says nothing gives no consent, and nothing reads ``event.text`` or the turn text instead."""
    return () if getattr(event, "internal", False) else _words(getattr(event, "_said", None))


def _words(recorded: Any) -> tuple:
    return tuple("\n".join([*spoken, typed]).strip() for typed, _c, spoken in recorded or ())


class SteerMetadata(dict):
    """``steer_display_metadata``'s dict plus ``said``: ``(sender id, words per message)`` of each steer in the text
    that the gateway took consent words from (``run_busy._steer_consent``); None = the text was not steered through the
    gateway. An attribute, so it is never persisted."""

    said: Any = None


def leftover_said(meta: Any, source: Any) -> Any:
    """``_said`` of the turn an unread steer becomes: one ``Said`` per message of *source*'s user, so each stays its
    own."""
    steers = getattr(meta, "said", None)
    return steers if steers is None else tuple(
        Said(text) for sender, texts in steers if sender == str(getattr(source, "user_id", None)) for text in texts)


def followup_words(event: Any, meta: Any, source: Any) -> tuple:
    """``sender_words`` of a follow-up turn: its event's, else those of the leftover steer that opens it eventless."""
    return sender_words(event) if event is not None else _words(leftover_said(meta, source))


def steer_display_metadata(drained_text: Any, entries: Any) -> dict:
    """``display_metadata`` for the ONE user row a drained steer buffer becomes (t_b8fbfc54). ``entries`` are the
    gateway's provenance entries for that buffer, ``(text, internal, record)``. The row carries the record only
    when it is exactly one entry, that entry is the whole drained text and it has a record; a row built from
    several messages, or from text no entry accounts for (a steer that bypassed the gateway), carries the first
    record marked ``merged``, which approves nothing. No record on any entry: ``{}``."""
    entries = [e for e in entries or () if isinstance(e, tuple) and len(e) >= 2]
    out = SteerMetadata()
    out.said = [e[3][1:] for e in entries if len(e) > 3 and e[3]]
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
