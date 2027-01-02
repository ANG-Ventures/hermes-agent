"""The adapter's own account of who sent an inbound message (t_118d31b1).

A Telegram user turn's ``display_metadata`` carries ``inbound_record``, built by the adapter from the
update itself, never from message text: ``from_id`` (the update's sender), ``chat_id``, ``message_id``,
``date`` (Telegram's server time), ``kind`` (what the message is: ``voice``, ``audio``, ``photo``, ... or
``text``), ``text`` (the raw message text or caption), ``forwarded`` (the message carries a forward origin),
``edited`` and ``quoted`` (it holds words that are not the sender's own, ``_quoted``; None when the update cannot say,
and a reader takes only False as "no quote").
A voice/audio message whose one clip the gateway transcribed itself also carries ``transcript`` and
``transcript_source`` (the STT provider), set by ``attach_transcript`` from the STT result, never from the
composed turn text (t_239103a9). A batch that absorbed a second message is ``merged``: it is no
longer one message. A queued message whose text ``/queue edit`` replaced is ``edited``.
Readers (hermes-home ``scripts/shopper-codex/chat_gate.py``, Amazon chat-buy
approvals) treat a row without the record, or with ``forwarded``/``edited``/``merged`` set, as no proof.
Internal (self-injected) events never carry one. A message steered into a running turn keeps its record on
the steer row the agent writes (``steer_display_metadata``, t_b8fbfc54); a row built from several steers is
``merged``. So does one that redirects the turn while the model writes (its correction row), and the turn a
command (``/queue``, ``/moa``, ``/goal``, a ``/steer`` too late for the turn) makes of its message: ``text`` is the
message as sent, command included (t_a93e8c07). With ``security.mask_card_numbers_user_messages`` on, a stored
record that held a card number is masked, ``redacted`` and ``edited`` (``_stored``, t_aeb0267c).
A Discord message that opens a turn carries one too (``event_record``, t_dd6ceb09); its ``text`` is without the bot's
mention, and its ``transcript`` is of every clip of his own, never of one on the message he replied to. One steered into a
running turn does not (``steer_record``).
A message that comes through a connector carries the record its adapter made there (``fabric.connector.core.contract``).

None of this says which chat message a memory came from: that is ``chat_message``, by the rule in ``agent.turn_author``.
"""

from __future__ import annotations

import asyncio
import filecmp
import hashlib
import logging
import os
import re
import shutil
import uuid
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
from copy import copy
from functools import partial
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, NamedTuple, TypeVar

from agent.interrupt_control import current_steer_senders, steer_senders
from agent.memory_manager import group_capture_off
from agent.redact_cards import cut_like, hidden_across, said_words
from agent.turn_author import (
    NOTICE, UNKNOWN, UNKNOWN_SENDER, contributions, joined_messages, joined_names, joint_senders, message_ids,
    sender_names, with_message_ids)
from gateway import wake_digest, written
from gateway.config import Platform, session_isolation_flags
from gateway.run_status_filter import status_chat_type
from gateway.session import is_shared_multi_user_session
from gateway.session_authorities import all_authorities
from gateway.session_identity import counted_alone, refresh_shared, replace_source
from session_rules.fork_markers import steer_origin_ids
from hermes_cli.config_backend import ConfigBackendUnavailable

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

KEY = "inbound_record"
#: Between a message id and the mark a connector puts behind it to tell two events with that id apart (an edit, a batch).
ID_MARK = "~"
# result key: the ``steer_display_metadata`` of the turn's leftover steer (t_b8fbfc54).
LEFTOVER_STEER_META = "_pending_steer_display_metadata"
# Telegram ``Message`` media attributes, checked in order; the first one present names the record's ``kind``.
_KINDS = ("voice", "audio", "video_note", "video", "animation", "photo", "document", "sticker", "location",
          "contact", "poll")
TRANSCRIBED_KINDS = ("voice", "audio")


def _quoted(message: Any, forwarded: bool) -> bool | None:
    """Whether a Telegram ``Message`` holds words its sender did not write (t_8c269c7b): a forward, an inline bot's
    text (``via_bot``), a reply that quotes a part of the other message, a blockquote. A reply that quotes nothing is
    False. None: a field is missing, or there is no text or caption to judge (a ``rich_message`` has its own blocks)."""
    try:
        if (forwarded or message.forward_origin is not None or message.via_bot is not None
                or message.quote is not None):
            return True
        text, entities = ((message.text, message.entities) if message.text
                          else (message.caption, message.caption_entities))
        if any(e.type in ("blockquote", "expandable_blockquote") for e in entities):
            return True
    except (AttributeError, TypeError):
        return None
    return False if isinstance(text, str) else None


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
            "edited": getattr(message, "edit_date", None) is not None, "quoted": _quoted(message, bool(forwarded))}


def event_record(event: Any, *, from_id: str, chat_id: str, text: str, kind: str, forwarded: bool, edited: bool) -> dict:
    """The record of an *event* whose adapter reads these off the platform's message (``MessageEvent.record_sender``)."""
    return {"platform": event.source.platform.value, "from_id": from_id, "chat_id": chat_id, "message_id": event.message_id,
            "date": event.timestamp.timestamp(), "kind": kind, "text": text or None, "forwarded": forwarded,
            "edited": edited, "quoted": forwarded or _own_text(text) != text}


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
    return _without_words(rec)


def _without_words(rec: dict) -> dict:
    return {**{k: v for k, v in rec.items() if k not in _SAID}, "redacted": True, "edited": True}


def _hides(words: str, numbers: set[str], masked_before: bool) -> bool:
    """Whether *words*, masked, show no card number. ``masked_before``: the queued text went through the mask already
    (``/queue``, a steer), so it no longer tells which number to look for, and *words* may show none at all."""
    from agent.redact_cards import holds_only_masked, shown_numbers
    return holds_only_masked(words, numbers) and not (masked_before and shown_numbers(words))


def _masked(rec: dict, turn_text: str, numbers: set[str], masked_before: bool) -> dict:
    """*rec* with no card number, CVC or expiry the turn text masks; *rec* itself when it holds none. A masked record
    keeps its other words: a purchase gate still reads "stop" in them. Only a number the record's own text hides (glued
    to a letter) drops them, also when another number in it was masked, or when only another copy of the words shows it
    (*numbers*)."""
    from agent.redact_cards import card_numbers, mask_alike
    said = {k: rec[k] for k in _SAID if isinstance(rec.get(k), str)}
    masked = {k: mask_alike(v, turn_text, all_values=masked_before) for k, v in said.items()}
    numbers = numbers | card_numbers(turn_text, said=True)
    if not all(_hides(words, numbers, masked_before) for words in masked.values()):
        return _without_words(rec)
    masked = dict(zip(masked, hidden_across(list(masked.values()), numbers, list(said.values())), strict=True))
    return rec if masked == said else {**rec, **masked, "redacted": True, "edited": True}


_MASKED_AS: ContextVar[bool | None] = ContextVar("card_mask_as", default=None)


@contextmanager
def masked_as(on: bool) -> Iterator[None]:
    """The words worked out in here are masked, or not, as they were when the setting was *on*: to compare with a row that
    was committed before the setting changed."""
    token = _MASKED_AS.set(on)
    try:
        yield
    finally:
        _MASKED_AS.reset(token)


def masking_on(runner: Any = None, source: Any = None) -> bool:
    """Whether the profile whose turn text this is masks card numbers in it: the one that owns *source* on *runner*,
    else the one in scope. One that cannot be read counts as on: a masked record approves nothing."""
    from agent.redact_cards import card_knob
    if (as_then := _MASKED_AS.get()) is not None:
        return as_then
    try:
        with runner._profile_scope_for_source(source) if runner is not None else nullcontext():
            return card_knob("mask_card_numbers_user_messages", unreadable=True)
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- the turn or the restart spool goes on, masked
        logger.warning("card mask setting unreadable; the inbound record is masked", exc_info=True)
        return True


#: Fewer digits (or X's of a masked number) than a card number has: no mask changes such words.
_MAY_HOLD_CARD = re.compile(r"[\dX](?:[^\dX]*[\dX]){14}")
_LONG = 4_000   # limit-reason: masking this many characters takes up to 20 ms (1,000,000 of them took 5 s, t_b2d9e239)


async def off_loop_if_long(words: Any, runner: Any, source: Any, work: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """``work(...)``, which masks *words*: in a thread when they are long and *source*'s profile masks them."""
    if len(said_words(words)) > _LONG and masking_on(runner, source):
        return await asyncio.to_thread(work, *args, **kwargs)
    return work(*args, **kwargs)


async def off_loop_for(event: Any, text: Any, runner: Any, work: Callable[..., _T]) -> _T:
    """``work(event, text)``, which masks *event*'s words and *text*, as ``off_loop_if_long``."""
    return await off_loop_if_long([text, event.text], runner, event.source, work, event, text)


def _stored(rec: dict, text: Any, runner: Any = None, source: Any = None, around: tuple = (),
            numbers: frozenset = frozenset(), masked_before: bool = False) -> dict:
    """A copy of *rec* as a row may hold it: a Matrix record always masked (t_d3f783da), any one when its profile masks
    the turn text (t_aeb0267c): *text*, behind the words *around* it (a quoted message, channel context). *numbers*,
    ``masked_before``: as in ``_hides``."""
    if rec.get("platform") == "matrix":
        rec = seal_normalized(rec, text)
    turn_text = said_words(*around, rec.get("transcript"), text)
    words = said_words(turn_text, *(rec.get(k) for k in _SAID))
    if not (numbers or masked_before or _MAY_HOLD_CARD.search(words)) or not masking_on(runner, source):
        return dict(rec)
    return dict(_masked(rec, turn_text, set(numbers), masked_before))


def _masked_said(said: Any, turn_text: str, numbers: set[str], masked_before: bool) -> tuple:
    """``MessageEvent._said`` as ``_masked`` keeps a record; a message whose number cannot be masked counts as
    unreadable (``WITHDRAWN``). ``masked_before``: any number or CVC his words show is hidden (``_hides``). A number that
    begins in one message, or in a caption, and ends in the next, or in the transcript, is masked in both."""
    from agent.redact_cards import mask_alike
    out, was = [], []
    for typed, clips, spoken in said:
        one = Said(mask_alike(typed, turn_text, all_values=masked_before), tuple(clips),
                   tuple(mask_alike(s, turn_text, all_values=masked_before) for s in spoken))
        clean = all(_hides(words, numbers, masked_before) for words in (one.typed, *one.heard))
        out.append(one if clean else Said(WITHDRAWN))
        was += [typed, *spoken] if clean else [WITHDRAWN]
    pieces = iter(hidden_across([w for one in out for w in (one.typed, *one.heard)], numbers, was))
    return tuple(Said(next(pieces), one.clips, tuple(next(pieces) for _ in one.heard)) for one in out)


def _each(value: Any, hide: Callable[[str], Any]) -> Any:
    """*value* (JSON) with *hide* over every string in it, keys aside."""
    if isinstance(value, str):
        return hide(value)
    if isinstance(value, dict):
        return {key: _each(one, hide) for key, one in value.items()}
    return [_each(one, hide) for one in value] if isinstance(value, list) else value


def spooled(runner: Any, fields: Any, source: Any, text: str) -> tuple:
    """``(text, event fields)`` as a restart spools them, and a durable admission commits them (``admitted``): with the
    owning profile's mask on, no copy of the words holds a card number that any of them shows, nor a CVC or expiry the
    turn on *text* would hide (t_264969f2, t_ed967b30). The text reads as the live mask leaves it. Reads the config: off
    the loop."""
    from agent.redact_cards import card_numbers, marks_every_value, mask_alike, shown_numbers, told_numbers
    held = fields or {}
    around = (held.get("channel_context"), held.get("reply_to_text"))
    said = [words for one in held.get("_said") or () for words in (one[0], *one[2])]
    joined = [one[3] for one in held.get("_made_of") or ()]
    prompt, parts = held.get("_goal_prompt"), held.get("_parts") or ()
    steers = "\n\n".join(words for _who, words in parts)
    writers = [written.Part(*part) for part in held.get("_written") or ()]
    out = dict(held)
    meta = held["metadata"] if isinstance(held.get("metadata"), dict) else {}
    rec = meta[KEY] if isinstance(meta.get(KEY), dict) else {}
    # What the platform says of the message beside its text: a poll's question, a contact, a file's name.
    beside = {name: value for name, value in (("whatsapp_native", meta.get("whatsapp_native")),
                                              ("media_filenames", held.get("media_filenames")),
                                              (_KEPT_NAMES, held.get(_KEPT_NAMES))) if value}
    kept = wake_digest.as_reads(meta.get(wake_digest.KEPT_READS_KEY))
    names: list[str] = []
    _each(beside, names.append)
    repeats = wake_digest.repeats(meta)
    _each(repeats, names.append)
    turn_text = said_words(*said, *around, text)   # his words may hold a number the queued text lost to the mask
    copies = said_words(*said, *joined, prompt, steers, *(rec.get(k) for k in _SAID), *names, *kept)
    # A cached file is named as its sender named it; a transcribed clip has left ``media_urls`` but not his words.
    files = [os.path.basename(path) for path in held.get("media_urls") or () if isinstance(path, str)]
    files += [clip for one in held.get("_said") or () for clip in one[1]]
    names += files
    copies = said_words(copies, *files)
    numbers = card_numbers(said_words(turn_text, copies, written.join_parts(writers)), said=True) | told_numbers(said_words(turn_text, copies))
    masked_before = marks_every_value(turn_text, numbers)
    if masked_before:
        numbers |= shown_numbers(said_words(copies, *around, " ".join(said)))
    if rec:
        meta = {**meta, KEY: _stored(rec, text, runner, source, (*said, *around), frozenset(numbers), masked_before)}
        out["metadata"] = meta
    if not (numbers or masked_before) or not masking_on(runner, source):
        return text, None if fields is None else out
    masked = mask_alike(text, turn_text, numbers=numbers, all_values=masked_before,
                        json_quoting=not (kept or repeats))   # a wake's copies are cut from it: same length
    hide = partial(mask_alike, turn=turn_text, numbers=numbers, all_values=masked_before)
    out.update({name: hide(held[name], json_quoting=True) for name in ("channel_context", "reply_to_text")
                if isinstance(held.get(name), str)})
    if "whatsapp_native" in beside:
        out["metadata"] = {**meta, "whatsapp_native": _each(beside["whatsapp_native"], hide)}
    out.update({name: _each(beside[name], hide) for name in ("media_filenames", _KEPT_NAMES) if name in beside})
    if repeats:
        out["metadata"] = {**out["metadata"], **_each(repeats, hide), **wake_digest.masked_cards(meta, text, masked, hide)}
    if kept:
        out["metadata"] = {**out["metadata"], wake_digest.KEPT_READS_KEY: wake_digest.masked_reads(meta, text, masked, hide)}
    if held.get("media_urls"):
        out["media_urls"] = [_renamed(path, hide) for path in held["media_urls"]]
    if held.get("_said"):
        now = {os.path.basename(old): os.path.basename(new)   # a clip is found by the name of its file
               for old, new in zip(held.get("media_urls") or (), out.get("media_urls") or ()) if isinstance(old, str)}
        said = [Said(one[0], tuple(now.get(clip) or hide(clip) for clip in one[1]), one[2]) for one in held["_said"]]
        out["_said"] = _masked_said(said, turn_text, numbers, masked_before)
    if held.get("_made_of"):   # as ``_said``, and its files as ``media_urls``
        words = _masked_said([Said(one[3]) for one in held["_made_of"]], turn_text, numbers, masked_before)
        moved = dict(zip(held.get("media_urls") or (), out.get("media_urls") or ()))
        out["_made_of"] = tuple(
            Sent(*one[:3], kept.typed, tuple(moved.get(path, path) for path in one[4]
                                             if path in moved or hide(os.path.basename(path)) == os.path.basename(path)))
            for one, kept in zip(held["_made_of"], words))
    if prompt:   # it stays the start of the text, so an ended goal can still cut it
        starts = text.startswith(prompt) and len(masked) == len(text)
        out["_goal_prompt"] = masked[:len(prompt)] if starts else hide(prompt, json_quoting=True)
    if parts:   # masked as one text: a number may begin in one and end in the next
        cut = cut_like(hide(steers), [words for _who, words in parts])
        out["_parts"] = tuple((who, words) for (who, _words), words in zip(parts, cut))
    if writers:
        out["_written"] = written.masked(writers, text, masked)
    return masked, None if fields is None else out


def _renamed(path: Any, hide: Callable[[str], str]) -> Any:  # noqa: atomic-write-on-loop ``spooled`` runs in the thread that writes the record
    """*path* of a cached file, or of a second one beside it when its name holds a number: the replay opens it there. The
    first stays, this process may still run the message. Raises nothing: a message is worth more than its file."""
    if not isinstance(path, str) or "://" in path or (name := hide(os.path.basename(path))) == os.path.basename(path):
        return path
    folder = os.path.dirname(path)
    kept, part = os.path.join(folder, name), os.path.join(folder, f".{uuid.uuid4().hex}.part")
    try:
        if os.path.exists(kept) and not filecmp.cmp(path, kept, shallow=False):   # another card with the same last four
            kept = os.path.join(folder, f"{uuid.uuid4().hex[:8]}_{name}")
        try:
            shutil.copy2(path, part)
            os.replace(part, kept)   # whole or not at all: a full disk leaves no half of a file under this name
        finally:
            with suppress(OSError):
                os.unlink(part)
    except OSError as exc:   # the replay looks for the first one (``spooled_file``). No traceback: it quotes the path
        logger.warning("a file of a spooled message was not copied to a masked name: %s", type(exc).__name__)
        return os.path.join(folder, f"{_file_digest(path) or uuid.uuid4().hex}{_NOT_COPIED}{name}")
    return kept


_NOT_COPIED = ".not-copied."


def _file_digest(path: Any) -> str:
    """The SHA-256 of a file's bytes, which tell nothing of its name; empty when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        return ""


def spooled_file(path: Any) -> Any:
    """Where the replay opens a spooled *path*: there, or at the file it was to be a copy of when that copy failed. That
    one is known by its bytes: another file may have the same name once the number in it is hidden."""
    from agent.redact_cards import all_behind_card_mask
    if not isinstance(path, str) or "://" in path or os.path.exists(path):
        return path
    digest, failed, name = os.path.basename(path).partition(_NOT_COPIED)
    if not failed:
        return path
    return next((str(one) for one in all_behind_card_mask(Path(path).with_name(name)) if _file_digest(one) == digest), path)


# Not an event field: the file names in ``media_urls``, which the admission's retained copies would keep.
_KEPT_NAMES = "_kept_names"

# The event fields a durable admission commits beside the text (``session_envelope``), and the two that tell of a number.
_ADMITTED = ("reply_to_text", "channel_context", "media_filenames", "metadata", "_said", "_written", "_made_of")


def _admitted_fields(event: Any) -> dict:
    return {**{name: getattr(event, name) for name in _ADMITTED},
            _KEPT_NAMES: [os.path.basename(path) for path in event.media_urls or ()]}


def may_hold_card(event: Any) -> bool:
    """Whether ``admitted`` could change *event*: a cheap look, so a message without a number costs no thread."""
    words = repr([event.text, _admitted_fields(event)])
    return sum(ch == "X" or ch.isdecimal() for ch in words) >= 15   # the shortest card number, masked or not


def admitted(runner: Any, event: Any) -> Any:
    """*event* as a durable admission may hold it (``spooled``); *event* itself when nothing in it is masked. Its files
    stay where they are: ``kept_names`` are those their retained copies get."""
    fields = _admitted_fields(event)
    text, masked = spooled(runner, fields, event.source, event.text)
    if text == event.text and masked == fields:
        return event
    out = copy(event)
    for name, value in {"text": text, **masked}.items():
        setattr(out, name, value)
    return out


def kept_names(event: Any) -> list | None:
    """The file names the retained copies of an ``admitted`` *event*'s media get; None = their own."""
    return getattr(event, _KEPT_NAMES, None)


def row_content(content: Any, runner: Any = None, source: Any = None, turn: Any = "", beside: str = "",
                numbers: Iterable[str] = ()) -> Any:
    """The *content* of a user row the gateway writes itself, masked as the agent masks the one it writes
    (``mask_said_content``). *turn*: the text the turn runs with; *beside*: the row's other words; *numbers*: those other
    messages of the same request show."""
    from agent.redact_cards import mask_said_content
    around = said_words(turn, beside)
    if not _MAY_HOLD_CARD.search(said_words(around, content)) or not masking_on(runner, source):
        return content
    return mask_said_content(content, around, numbers)


def words_to_name(words: str) -> str:
    """The *words* of a message as its name holds them (``fabric_turn._parts``): the same whether they come from the
    platform, from a joined turn or from a store, which hides a CVC by the card number of another message."""
    from agent.redact_cards import mask_every_value
    return mask_every_value(row_content(words)) if masking_on() else words


def log_preview(words: Any, runner: Any = None, source: Any = None) -> str:
    """The start of a person's *words* for a log line, on one line. Masked before it is cut: a cut number is none."""
    shown = row_content((words or "")[:_LONG], runner, source).replace("\n", " ")
    return row_content(shown, runner, source)[:80]


def typed_title(title: Any, runner: Any = None, source: Any = None) -> Any:
    """A session *title* a person typed, masked before and after what stood on several lines, or around a character nobody
    sees, is joined as the store does. One too long stays so, for the store to refuse; as typed with the setting off."""
    from persistence.conversation.sessions import clean_title
    if not masking_on(runner, source):
        return title
    return row_content(clean_title(row_content(title, runner, source)) or "", runner, source)


async def mask_command(event: Any, runner: Any) -> None:
    """Mask the text of a slash command before anything reads its arguments: most commands store or send them on their
    own (a goal, a card, a side question), where no turn masks them. Any other text is left to its turn."""
    if event.get_command():
        event.text = await off_loop_for(event, "", runner, lambda one, _text: event_words(one.text, one, runner))


def typed_words(value: Any) -> Any:
    """``row_content`` of every text in *value* (JSON): the arguments of a goal or loop call."""
    return _each(value, row_content)


#: How the gateway and the WhatsApp bridge begin the name of a received file: twelve random digits make it one file's own.
_CACHED_NAME = re.compile(r"[a-z]+_[0-9a-f]{12}_")


def masked_name(name: str, mask: Callable[[str], str] = row_content) -> str:
    """A file's *name* with no card number; the quotes the mask puts around a bare JSON number are no part of a name.
    The bridge writes ``_`` for a line break, a blank and any other sign, so each is also read as a line break, which may
    stand anywhere in a number."""
    apart = (once := mask(name)).replace("_", "\n")
    if (masked := mask(apart)) == apart and once == name:
        return name
    masked = masked.replace('"', "")
    return "".join("_" if was == "_" else now for was, now in zip(name, masked)) if len(masked) == len(name) else masked.replace("\n", "_")


def _named_without_card(path: str, mask: Callable[[str], str]) -> str:
    folder, name = os.path.split(path)
    own = _CACHED_NAME.match(name)
    return os.path.join(folder, own[0] + masked_name(name[own.end():], mask)) if own else path


def renamed_file(path: str) -> str:
    """Where the file once at *path* is now, if ``without_card_in_name`` renamed it; else *path*."""
    from agent.redact_cards import mask_said_content
    if os.path.lexists(path):
        return path
    kept = _named_without_card(path, mask_said_content)
    return kept if kept != path and os.path.lexists(kept) and _in_platform_cache(Path(path).parent) else path


def without_card_in_name(path: Any, runner: Any = None, source: Any = None) -> Any:  # noqa: atomic-write-on-loop a rename
    """*path* of a received file in the platform cache, renamed when its name holds a card number. Asking again for the
    old path gives the new one: the random part of the name stays, so no other file has it. A file named otherwise, or
    outside the cache, is one of the user's or the agent's own and stays, as do the retained inputs (``native-inputs``),
    which are named by their bytes. Raises nothing."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return path
    kept = _named_without_card(path, lambda name: row_content(name, runner, source))
    try:
        if kept == path or not _in_platform_cache(Path(path).parent):
            return path
        if os.path.lexists(path):
            os.rename(path, kept)
    except OSError as exc:   # no traceback: it quotes the path
        if not os.path.lexists(kept):   # else another reader of the message was first
            logger.warning("a received file kept a card number in its name: %s", type(exc).__name__)
            return path
    return kept if os.path.lexists(kept) else path


def _in_platform_cache(folder: Path) -> bool:
    from gateway.platforms.base import _profile_dirs
    from hermes_constants import get_hermes_home, get_routing_process_hermes_home
    folder = folder.resolve()   # a link in the cache may lead to a folder of the user's own
    if "native-inputs" in folder.parts:
        return False
    homes = {Path(get_hermes_home()), Path(get_routing_process_hermes_home()), *_profile_dirs()}
    kinds = ("cache", "document_cache", "image_cache", "audio_cache", "video_cache")
    return any(folder.is_relative_to((home / kind).resolve()) for home in homes for kind in kinds)


def name_cached_files(event: Any, runner: Any) -> None:
    """``without_card_in_name`` for the files of an arriving *event*, as the profile it is routed to says: the adapter
    cached them before anyone knew which one that is. The event names them by the new path everywhere."""
    renamed = {old: new for old in event.media_urls or ()
               if (new := without_card_in_name(old, runner, event.source)) != old}
    if not renamed:
        return
    event.media_urls = [renamed.get(path, path) for path in event.media_urls]
    for old, new in renamed.items():
        event.text = (event.text or "").replace(old, new)
    names = {os.path.basename(old): os.path.basename(new) for old, new in renamed.items()}
    if event._said:
        event._said = tuple(Said(one[0], tuple(names.get(clip, clip) for clip in one[1]), one[2]) for one in event._said)


def titled(title: Any, runner: Any = None, source: Any = None) -> Any:
    """The stored form of ``typed_title`` (``sanitize_title``, whose ``ValueError`` it raises)."""
    from persistence.conversation.sessions import sanitize_title
    return sanitize_title(typed_title(title, runner, source))


def submitted(payload: dict, runner: Any = None, source: Any = None) -> dict:
    """A client's prompt (``SessionAuthority._submit``) as its admission may hold it: the text, the text sent to the
    model instead, what he said aloud before it, the title preview and the quote, each masked beside the others. A retry
    is judged by these words too: a digest of the ones he typed would give the number away (its last four are shown)."""
    from gateway.session_display import admit_display, display_words, row_display
    shown, cli = payload.get("display_v1") or {}, payload.get("cli_turn_v1") or {}
    text, sent, surface = payload["text"], cli.get("api_text") or "", payload.get("surface_v1") or {}
    around = {name: surface[name] for name in ("voice_context", "system_context") if surface.get(name)}
    hide = partial(row_content, runner=runner, source=source)
    turn, beside = said_words(*around.values(), sent, text), display_words(shown)   # a CVC is known by the number near it
    out = {**payload, "text": hide(text, turn=turn, beside=beside)}
    if sent:
        out["cli_turn_v1"] = {**cli, "api_text": hide(sent, turn=turn, beside=beside)}
    if around:
        out["surface_v1"] = {**surface, **{name: hide(words, turn=turn, beside=beside) for name, words in around.items()}}
    kept = row_display(shown, hide, turn)
    if any(kept[name] != shown[name] for name in kept):   # quoting a JSON value makes it longer: cut to the limits again
        out.update(admit_display({"display_kind": shown.get("kind"), **kept}))
    return out


#: What a message of a request holds words in, whoever wrote it: a client sends the whole conversation, its own
#: instructions and earlier answers that repeat a number included.
_MESSAGE_WORDS = ("content", "api_content", "tool_calls", "tool_call_id")   # the id as in the call it answers


def client_words(text: Any, history: Any, runner: Any = None, source: Any = None, beside: Iterable[Any] = ()) -> tuple:
    """``(text, history)`` of an API request as its admission may hold them, or a remote server may get them. A number any
    message shows, or any of the words *beside* them, is hidden in all. *beside*: other copies of the rows' words, in the
    order of the rows, and then whatever else was said."""
    from agent.redact_cards import card_numbers
    if not masking_on(runner, source):
        return text, history
    beside = list(beside)
    rows = [row for row in history or () if isinstance(row, dict)]
    shown = [text, *beside, *(row.get(name) for row in rows for name in _MESSAGE_WORDS[:2])]
    numbers = set().union(*(card_numbers(said_words(one), said=True) for one in shown))
    hide = partial(row_content, runner=runner, source=source, numbers=numbers)

    def masked(row: Any, copy: Any) -> Any:
        if not isinstance(row, dict):
            return row
        copy = said_words(copy, *(row.get(name) for name in _MESSAGE_WORDS[:2]))   # a CVC is known by the number near it
        return {**row, **{name: hide(row[name], turn=copy) if name != "tool_calls" else _each(row[name], hide)
                          for name in _MESSAGE_WORDS if row.get(name)}}
    return hide(text), history and [masked(row, copy) for row, copy in zip(history, chain(beside, repeat("")))]


def client_request(text: Any, history: Any, instructions: Any) -> tuple:
    """``client_words`` of a request with its system message: ``(text, history, instructions)``."""
    text, rows = client_words(text, [{"content": instructions}, *(history or ())])
    return text, history and rows[1:], rows[0]["content"]


async def sent_history(text: Any, rows: list, runner: Any, source: Any, beside: Iterable[Any] = ()) -> tuple:
    """``(text, rows)`` as a remote server may get them: rows stored before the setting was on still hold a number."""
    if not masking_on(runner, source):
        return text, rows
    return await asyncio.to_thread(client_words, text, rows, runner, source, beside)


def event_words(words: Any, event: Any, runner: Any = None, turn: Any = "") -> Any:
    """``row_content`` of *words* a row keeps of *event*: *turn* is behind its text, what it quotes and its context."""
    around = (getattr(event, name, None) for name in ("channel_context", "reply_to_text", "text"))
    return row_content(words, runner, getattr(event, "source", None), said_words(*around, turn))


class Sent(NamedTuple):
    """One platform message of a turn, by what names it when the platform delivers it again
    (``fabric_turn._parts``): its id, its edit, its adapter's ``delivery_id``, what its sender wrote, and the paths of
    the files the turn has of it. ``MessageEvent._made_of`` holds one per message, in the order of the turn's text."""
    message_id: str | None
    revision: str | None = None
    delivery_id: str | None = None
    words: str = ""
    files: tuple = ()


def sent(event: Any) -> tuple:
    """The platform messages *event* is made of. Of one that was joined with no other it is read from the event, so
    it is asked before a skill, a transcript or a file's text is put into the text (``note_sent``)."""
    if noted := getattr(event, "_made_of", None):
        return tuple(Sent(*one[:-1], tuple(one[-1])) for one in noted)     # lists, from a restart's spool
    typed = sender_typed(event)
    message_id = getattr(event, "message_id", None)
    return (Sent(str(message_id) if message_id else None, getattr(event, "edit_revision", None),
                 getattr(event, "delivery_id", None), (getattr(event, "text", None) or "") if typed is None else typed,
                 tuple(getattr(event, "media_urls", None) or ())),)


def note_sent(event: Any) -> None:
    """*event*'s turn is about to be prepared: what it is made of is kept as it came."""
    event._made_of = sent(event)


def _sent_together(target: Any, others: tuple) -> tuple:
    """``_made_of`` of *target* once it absorbs *others*. Asked before their text and files are joined, or *target* was
    noted before (``note_sent``: Telegram's batches)."""
    return (*sent(target), *(one for other in others for one in sent(other)))


def mark_merged(target: Any, *others: Any) -> None:
    """``target`` absorbed ``others`` (text or media batching): its record no longer names one message, and its
    ``_said`` is that of the batch. Rebinds a fresh ``metadata`` dict, so a shallow copy's source
    event keeps its own record."""
    target._written = written.merged(target, others)
    if others:
        # The turn's row will carry one message id. An adapter that reads its chats again after a restart (Discord)
        # asks here which other messages the turn stands for, or it finds them in no row and runs them again. An unread
        # steer has no id of its own: its text names its messages.
        ids = [mid for e in (target, *others) for mid in (
            *(steer_origin_ids(getattr(e, "text", None)) if getattr(e, "message_id", None) is None else (e.message_id,)),
            *(getattr(e, "_constituent_message_ids", None) or ()), *getattr(e, "merged_message_ids", ()))]
        target.merged_message_ids = tuple(dict.fromkeys(str(mid) for mid in ids if mid is not None))
    try:  # every merge site calls this, also on Discord (no record): session_model consent reads it (t_bd8162f6)
        if any(e._contributions is not None for e in (target, *others)):   # a steer nobody read is among them
            target._contributions = tuple([chat_message(e, e.message_id) for e in (target, *others)])
        target._made_of = _sent_together(target, others)   # before ``_said`` is the batch's
        target.inbound_merged, target._said_apart = True, False
        target._maybe_answered = any(getattr(e, "_maybe_answered", False) for e in (target, *others))
        for files in ("_followup_files", "_update_files", "_spooled_updates"):
            setattr(target, files, tuple(dict.fromkeys(f for e in (target, *others) for f in getattr(e, files, ()))))
        parts = [getattr(e, "_said", None) for e in (target, *others)]
        if any(p is not None for p in parts):   # typed messages of one sender stay his, each its own; else none
            who = {getattr(e, "user_id", None) or getattr(getattr(e, "source", None), "user_id", None) for e in (target, *others)}
            typed = len(who) == 1 and None not in who and all(p and not any(s[1] for s in p) for p in parts)
            target._said = tuple(s for p in parts for s in p or ()) if typed else ()
        target._parts = None   # its text is no longer the joined steers
        target._senders = tuple(dict.fromkeys(s for e in (target, *others) for s in _senders(e)))
        _share_merged(target, others)
        # Messages of two chats, or one whose text was replaced: no list of ids says where the batch was said.
        target._one_message = (all(e._one_message for e in (target, *others))
                               and len({_stands_in(e, e.message_id) for e in (target, *others)}) == 1)
    except Exception:
        pass
    meta = getattr(target, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if isinstance(rec, dict):
        target.metadata = {**meta, KEY: {**rec, "merged": True}}
    if (getattr(target, "internal", False) is True and getattr(target, "message_id", None) is None
            and getattr(target, "merged_message_ids", ())):
        # A head of the gateway's own (the resume after a restart) has no id: its row then named no message at all,
        # and the next start gave the person's again. A person's joined prompt without one keeps none: its held ids
        # name all of its messages.
        target.message_id = target.merged_message_ids[0]


def words_mixed(event: Any) -> bool:
    """*event* is a batch whose ``_said`` is no consent; a pair ``MessageEvent.join_message`` joined keeps its own."""
    return bool(getattr(event, "inbound_merged", False)) and not getattr(event, "_said_apart", False)


def mark_edited(event: Any) -> None:
    """``/queue edit`` replaced the text of a queued *event*: its record keeps the original words, ``edited``, so they
    approve nothing, and no message said the new text (``one_message``). Rebinds a fresh ``metadata`` dict, as
    ``mark_merged`` does. The new text is another input than the message (``Sent``), so no adapter's name of the
    message's version stands for it beside the id."""
    message_id = getattr(event, "message_id", None)
    event._one_message, event._made_of = False, (Sent(
        str(message_id) if message_id else None, getattr(event, "edit_revision", None),
        None if message_id else getattr(event, "delivery_id", None), getattr(event, "text", None) or "",
        tuple(getattr(event, "media_urls", None) or ())),)
    meta = getattr(event, "metadata", None)
    if isinstance(meta, dict) and isinstance(rec := meta.get(KEY), dict):
        event.metadata = {**meta, KEY: {**rec, "edited": True}}


def _share_merged(target: Any, others: tuple) -> None:
    """A batch is shared when one of its messages is, and only a failed member count when no message proves it. On a copy:
    the messages keep their own source."""
    said = [(e.source.shared_session, e.source.shared_unproven) for e in (target, *others)]
    flags = (True, (True, False) not in said) if any(shared for shared, _unproven in said) else said[0]
    # As new as the newest count that says the same: a newer one of two is news the next message still brings.
    counts = [at for e in (target, *others) if e.source.shared_session == flags[0]
              and (at := e.source.members_counted_at) is not None]
    if (*flags, counted := max(counts, default=None)) != (*said[0], target.source.members_counted_at):
        target.source = replace_source(target.source, shared_session=flags[0], shared_unproven=flags[1],
                                       members_counted_at=counted)


def recounted(live: Any, source: Any) -> None:
    """A person's message whose chat's members could be counted ends the failed count *live* opened with; else the newest
    count wins, as on the stored route (``refresh_shared``), and is remembered also when it says the same, so an older
    one that answers late changes nothing: text a client sends into that session goes by *live*'s source. Only for a
    message a person sent (``_admit_native``): a wake counts nobody, nor does a relay frame without ``shared_session``."""
    was, counted = getattr(live, "source", None), source.members_counted_at
    if was is None or counted is None or source.shared_unproven:
        return
    if was.shared_unproven:
        live.source = replace_source(was, shared_session=source.shared_session, shared_unproven=False, members_counted_at=counted)
        return
    route: Any = SimpleNamespace(origin=was)
    refresh_shared(route, source, counted_alone(source))
    live.source = route.origin


def steer_handed_back(runner: Any, session_key: str, meta: Any) -> None:
    """An unread steer goes back to the client whose turn it was meant for, as text: the client sends it as a turn of its
    own, which runs on the live session's source (``execute_admission``). When the steer's chat was shared, or its members
    could not be counted, that source says so until the next count (``recounted``), as after a turn such a message opened.
    With group capture on nothing reads it, so nothing changes."""
    if not getattr(meta, "shared", False) or not group_capture_off(None):
        return
    for authority in all_authorities(runner):
        for live in authority.sessions.values():
            if live.route == session_key and live.source is not None:
                live.source = leftover_source(meta, live.source)


def label_sender(config: Any, event: Any, source: Any, text: str) -> str:
    """``[Name] text`` in a session shared across participants, so the agent can tell who spoke; the same label whether
    the message opens a turn or lands mid-turn (steer / redirect). A client's text (``client_writers``) gets none: it
    runs on the source of the chat's opener, who did not write it. Display names are attacker-influenceable: newlines
    and control characters are neutralized, or a hostile name masquerades as a markdown section. On Slack the speaker's
    verifiable ``<@U…>`` id rides along, a trusted target for "mention me" (#17916). A batch names each of its senders."""
    from gateway.platforms.helpers import tag_safe_display_name
    group_per_user, thread_per_user = session_isolation_flags(config, source.platform)
    if not source.user_name or _senders(event) == UNKNOWN or not is_shared_multi_user_session(
            source, group_sessions_per_user=group_per_user, thread_sessions_per_user=thread_per_user):
        return text
    senders = _senders(event)
    people = {i or n: (i, n or i or UNKNOWN_SENDER) for i, n, *_bot in senders} if len(senders) > 1 else {
        None: (source.user_id, source.user_name)}

    def tag(sender_id: Any, name: str) -> str:
        # The tag's own delimiters are dropped too, so a name can neither end the [Name] prefix early,
        # forge bracketed structure, nor a second "| Slack user <@id>" span (#127053).
        name = tag_safe_display_name(name)
        return f"{name} | Slack user <@{sender_id}>" if source.platform == Platform.SLACK and sender_id else name
    return f"[{' and '.join(tag(*who) for who in people.values())}] {text}"


def _senders(event: Any) -> tuple:
    """Everyone whose words *event* holds, ``(id, name)`` or a bot's ``(id, name, True)``: its own sender, or those of
    the batch it became. The sender rides on the event, else its source (a shared observed-group source has no user)."""
    if batch := getattr(event, "_senders", None):
        return tuple(map(tuple, batch))   # lists when the event was replayed after a restart
    source = getattr(event, "source", None)
    who = event if getattr(event, "user_id", None) is not None else source
    sender_id, name = getattr(who, "user_id", None) or None, getattr(who, "user_name", None) or None
    if name is None and sender_id is not None and sender_id == getattr(source, "user_id", None):
        name = getattr(source, "user_name", None) or None
    return (_sender(source, sender_id, name),)


def one_message(event: Any) -> bool:
    """Whether *event* is one platform message: not a batch, an edited queue item, nor a stored row or a connector's
    frame that does not say so."""
    return event._one_message and not event.inbound_merged and len(event._made_of or ()) < 2


def as_sent(event: Any) -> bool:
    """Whether *event* is ``one_message``, or a batch of one chat's messages that names each of them (``_made_of``) and
    holds them as they were sent."""
    return event._one_message and (one_message(event) or len(event._made_of or ()) > 1)


def _stands_in(event: Any, message_id: Any) -> tuple:
    """``(platform, chat id)`` of where *event*'s message *message_id* stands."""
    source, chat_id = event.source, event.source.chat_id
    if source.auto_thread_created and str(source.message_id) == str(message_id):
        chat_id = source.parent_chat_id   # Discord opened the thread for this message, which stands in the channel
    return getattr(source.platform, "value", source.platform), chat_id


def chat_message(event: Any, message_id: Any) -> dict[str, Any] | None:
    """The chat message *event* is, ``{"platform", "chat_id", "message_id"}``, for memory provenance only. A batch adds
    ``message_ids``: *message_id*, the one its row carries, then the others in the order of its text. Without *message_id*
    (unread steers that became a turn) the first of them leads. None when it is no message of a chat, or when it cannot be
    told which (``as_sent``). What unread steers became is what each was when it was steered (``_contributions``)."""
    if event.internal or not event._one_message:
        return None
    if event._contributions is None:
        return _message_itself(event, message_id)
    said = joined_messages(event._contributions)
    if said is None or message_id is None:
        return said
    ids, opener = message_ids(said), str(message_id)
    return with_message_ids(said, list(dict.fromkeys([opener, *ids]))) if opener in ids else None


def row_tells(event: Any) -> bool:
    """Whether *event*, read again from a stored row, which keeps no ``_contributions``, is the same ``chat_message``."""
    return as_sent(event) and (event._contributions is None
                               or chat_message(event, event.message_id) == _message_itself(event, event.message_id))


def _message_itself(event: Any, message_id: Any) -> dict[str, Any] | None:
    """``chat_message`` of an event that came as it is."""
    if not as_sent(event):
        return None
    made_of = [one.message_id for one in sent(event)]
    opener = made_of[0] if message_id is None else str(message_id)
    ids = list(dict.fromkeys([opener, *made_of])) if len(made_of) > 1 else [opener]
    if None in ids:
        return None
    platform, chat_id = _stands_in(event, opener)
    return {"platform": platform, "chat_id": chat_id, "message_id": opener, **({"message_ids": ids} if len(ids) > 1 else {})}


def turn_message(api: Any, message_id: Any) -> dict[str, Any] | None:
    """``chat_message`` of the message, or messages, that opened the turn this context runs; those it takes in while it runs
    join them (``agent.turn_author.join_turn_messages``). None for an event that is not this turn's (*message_id* is the
    turn's own). A leftover steer's event has no id; the turn's is its record's, if it has one (``leftover_message_id``)."""
    from gateway.session_context import _SESSION_TURN_EVENT
    event = _SESSION_TURN_EVENT.get()
    if api is not None or event is None or str(event.message_id or message_id) != str(message_id):
        return None
    return chat_message(event, message_id)


def _sender(source: Any, sender_id: Any, name: Any) -> tuple:
    """One sender of ``_senders``. ``is_bot`` is the flag of *source*'s own user."""
    is_bot = bool(getattr(source, "is_bot", False)) and getattr(source, "user_id", None) in (None, sender_id)
    return (sender_id, name, True) if is_bot else (sender_id, name)


def steer_record(event: Any) -> dict | None:
    """The record *event* keeps when it is steered into a running turn. None on Discord: the steer's envelope names its
    sender there, and by the record's message id a turn made of an unread steer would get another prompt text (the
    triggering-message note) and quote that message."""
    rec = display_metadata(event).get(KEY)
    return None if rec is None or rec.get("platform") == Platform.DISCORD.value else rec


def steering(event: Any, internal: bool) -> Any:
    """``interrupt_control.steer_senders`` of the words *event* steers into a running turn, with its record: unknown
    without an event."""
    return steer_senders(NOTICE if internal else _senders(event), shared=event is not None and shared_chat(event.source),
                         record=steer_record(event),
                         message=None if internal or event is None else chat_message(event, event.message_id))


def steered_record() -> Any:
    """The record ``steering`` (or a redirect handed back as a steer) names for the text now being steered."""
    return current_steer_senders()[3]


def shared_chat(source: Any) -> bool:
    """Whether several people write in *source*'s chat, also in one its adapter keys ``dm`` (a Slack group DM)."""
    return (status_chat_type(source) or "dm") != "dm"


def drained_words(attrs: dict, text: str) -> Any:
    """``(senders, text)`` of each message in *text*, the agent's last steer drain: read off the drained parts, never by
    matching words, which two people may share. None for a drain that kept no parts (a stand-in agent)."""
    drained, parts = attrs.get("_steer_last_drain") or (None, None)
    return tuple(w for part in parts for w in part.words or ((part.senders, part.text),)) if parts and drained == text else None


def drained_shared(attrs: dict, text: str) -> bool:
    """Whether a message in *text*, the agent's last steer drain, came from a ``shared_chat``."""
    drained, parts = attrs.get("_steer_last_drain") or (None, None)
    return drained == text and any(part.shared for part in parts or ())


def drained_entries(attrs: dict, text: str, live: list, snapshots: list) -> tuple[list, list, tuple]:
    """``(entries, still live, parts)`` of *text*, the agent's last steer drain; the caller holds the provenance lock.
    A turn's last drain leaves ticketed transfers buffered, so their entries stay live. A part an earlier drain already
    held was taken back unread (``take_back_undispatched_steers``): its entry comes out of that drain's snapshot."""
    drained, parts = attrs.get("_steer_last_drain") or (None, None)
    if drained != text or not parts:   # a stand-in agent
        return live, [], ()
    tickets = {part.ticket for part in parts}

    def ours(entry: tuple) -> bool:
        return entry[4] is None or entry[4] in tickets

    taken_back: list = []
    for i, (old_text, entries, words, shared, old_parts) in enumerate(snapshots):
        if any(part is old for part in parts for old in old_parts):
            taken_back += filter(ours, entries)
            snapshots[i] = (old_text, [e for e in entries if not ours(e)], words, shared, old_parts)
    return taken_back + [e for e in live if ours(e)], [e for e in live if not ours(e)], tuple(parts)


def leftover_source(meta: Any, source: Any) -> Any:
    """*source* for the turn an unread steer becomes. It is the running turn's: when the steer's own chat was shared, or
    its members could not be counted, that holds for the new turn too."""
    if not getattr(meta, "shared", False) or shared_chat(source):
        return source
    return replace_source(source, shared_session=True, shared_unproven=True)


def leftover_contributions(meta: Any) -> tuple:
    """``MessageEvent._contributions`` of what a turn leaves over: one that names none unless *meta* says which."""
    return getattr(meta, "contributions", None) or (None,)


def leftover_writers(meta: Any, source: Any) -> dict[str, Any]:
    """The ``MessageEvent`` fields that say of which messages the turn an unread steer becomes is made, and who wrote it:
    none of the latter (it is *source*'s own user's) in a DM of one person. In a ``shared_chat`` words nobody recorded a sender for are an unknown sender's, and
    notices alone are nobody's (``NOTICE``)."""
    made_of = {"_made_of": getattr(meta, "made_of", None) or None, "_contributions": leftover_contributions(meta)}
    if not shared_chat(source):
        return made_of
    words = getattr(meta, "words", None) or ()
    return {**made_of, "_senders": joint_senders(who for who, _text in words) or UNKNOWN, "_parts": words}


def client_writers(source: Any, text: Any) -> dict[str, Any]:
    """The ``MessageEvent`` fields of *text* that a Desktop or API client sent into *source*'s idle chat: no sender came
    with it, and in a ``shared_chat`` the user on *source* is only the last one who opened it."""
    return {"_senders": UNKNOWN, "_parts": ((UNKNOWN, text),)} if shared_chat(source) else {}


def share_as_stored(runner: Any, source: Any) -> Any:
    """*source*, rebuilt from routing fields for a turn the gateway opens, marked shared when the chat's stored session is:
    a group DM is keyed ``dm``, so its fields alone read as a chat of one person. A failed lookup leaves *source* as it
    is: the turn matters more than the name its memory carries."""
    try:
        store = getattr(runner, "session_store", None)
        if store is not None and source.chat_type == "dm" and (not source.shared_session or source.shared_unproven):
            entry = store.lookup_by_session_key(store._generate_session_key(source))
            if getattr(getattr(entry, "origin", None), "shared_session", False) is True:
                source.shared_session, source.shared_unproven = True, False
    except Exception:  # noqa: BLE001 -- see above
        logger.warning("could not read whether chat %s is a group DM", getattr(source, "chat_id", None), exc_info=True)
    return source


async def off_loop(runner: Any, work: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """``work(...)``, which looks a chat up in *runner*'s session store: at once while the routing index is in memory, else
    in a thread. Loading the index, or the write it still owes, waits for whoever holds state.db, and the event loop
    never does."""
    state = getattr(getattr(runner, "session_store", None), "_state", None)
    if state is None or state.in_memory():
        return work(*args, **kwargs)
    return await asyncio.to_thread(work, *args, **kwargs)


async def client_source(runner: Any, live: Any) -> Any:
    """*live*'s source for the turn of a text a client sends, ``share_as_stored``: the session may have opened before its
    chat was known to be shared (a wake came first, somebody joined). A count that arrives during the look-up replaces
    that source, so it is asked again."""
    while (source := await off_loop(runner, share_as_stored, runner, live.source)) is not live.source:
        pass
    return source


def _save_noted(store: Any, session_key: str) -> None:
    try:
        store._save_entry(session_key)
    except Exception:  # noqa: BLE001 -- the next turn saves the route again
        logger.warning("could not save whether a DM is shared", exc_info=True)


async def keep_last_count(runner: Any, source: Any) -> None:
    """A message whose room members could not be counted (Matrix) goes by the last count: in a known group DM the session
    prompt and the ``[Name]`` stay as they are. In any other DM it stays unproven, shared for that message alone. A
    counted one is noted at once: a steer opens no turn, which would note it. The event loop never waits for the store:
    a change is noted in memory and saved behind the message, which keeps its place among the chat's others."""
    store = getattr(runner, "session_store", None)
    uncounted = getattr(source, "shared_unproven", False) is True
    if store is None or not (uncounted or source.platform == Platform.MATRIX):
        return
    note = partial(share_as_stored, runner, source) if uncounted else partial(store.note_shared, source)
    try:
        changed = await off_loop(runner, note)
        if not uncounted and changed:
            asyncio.get_running_loop().run_in_executor(
                None, copy_context().run, _save_noted, store, store._generate_session_key(source))
    except Exception:  # noqa: BLE001 -- the message matters more
        logger.warning("could not note whether chat %s is a group DM", getattr(source, "chat_id", None), exc_info=True)


def turn_writers(source: Any) -> tuple:
    """``(MessageEvent._parts, shared_chat, labelled, uncounted)`` of the turn this context runs. Per turn: people join a
    room while its agent is cached. *labelled*: whether the gateway put a ``[Name]`` in front of its text, None when nobody
    noted it. *uncounted*: shared only because the members could not be counted."""
    from gateway.session_context import _SESSION_TURN_EVENT
    event = _SESSION_TURN_EVENT.get()
    return (getattr(event, "_parts", None), shared_chat(source), getattr(event, "_sender_labelled", None),
            getattr(source, "shared_unproven", False) is True)


def turn_author(api: Any, source: Any) -> tuple:
    """``(author, authored)`` of the turn this context runs, for memory attribution only. ``authored``: the text is
    somebody's although the turn is ``internal`` (that flag is dispatch trust: an API request and a bot's delivery
    carry it too), so it is no notice of the gateway's. A batch of several senders is nobody's alone: it has every
    name (``names``), ``_senders`` (``senders``) and no ``id``, and is a bot's only when bots alone wrote it."""
    from gateway.session_context import _SESSION_TURN_EVENT
    from gateway.session_ingress import admission_author
    if api is not None:
        return api.get("turn_author"), bool(api.get("requested"))
    event = _SESSION_TURN_EVENT.get()
    if stamped := admission_author.get():
        return stamped, bool((getattr(event, "metadata", None) or {}).get("turn_author"))
    senders = (_senders(event) if event is not None
               else (_sender(source, source.user_id or None, source.user_name or None),))
    is_bot = all(any(bot) for _id, _name, *bot in senders)
    if len(senders) > 1:
        [names] = sender_names([senders])
        return {"id": None, "name": joined_names(names), "names": names, "senders": list(senders),
                "is_bot": is_bot}, False
    sender_id, name, *_bot = senders[0]
    return {"id": sender_id, "name": name, "is_bot": is_bot}, False


def attach_transcript(event: Any, audio_paths: Any, clips: Any) -> None:
    """Record the gateway's own STT result on a voice/audio record (t_239103a9). ``clips`` is one
    ``{"path", "transcript", "provider"}`` per clip the STT step finished. Only a message with exactly one clip and
    one non-empty transcript of it gets ``transcript``; anything else (several clips, a failed or empty STT, a
    record that is not voice/audio) writes ``transcript: None``, so a re-run cannot leave a stale one behind.
    Rebinds a fresh ``metadata`` dict, as ``mark_merged`` does.
    On Discord a turn also gets the clips of the message its sender replied to, and a message can hold several files:
    ``transcript`` is there what was heard in all clips of his own (``_said``), whatever its first file is."""
    meta = getattr(event, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    by_clip = isinstance(rec, dict) and rec.get("platform") == Platform.DISCORD.value and not rec.get("merged")
    if not isinstance(rec, dict) or not (by_clip or rec.get("kind") in TRANSCRIBED_KINDS):
        return
    paths = list(dict.fromkeys(audio_paths or []))
    done = [c for c in clips or [] if isinstance(c, dict) and c.get("path") in paths]
    text, source = None, None
    if by_clip:
        own = {name for one in getattr(event, "_said", None) or () for name in one[1]}
        his = [c for c in done if c.get("transcript") and os.path.basename(c["path"]) in own]
        if his:
            text, source = "\n".join(c["transcript"] for c in his), his[0].get("provider")
    elif len(paths) == 1 and len(done) == 1:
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


# A quoted block in typed text: ``> `` lines, and Discord's ``>>> `` to the end of the message. The first one may
# follow the bot's address and the command that lead the message (``@bot > ...``, ``/queue @bot edit 1 > ...``).
_ADDRESS = r"@[^\s>@]+(?:\s+|(?=>))"
LEAD = rf"\A\s*(?:{_ADDRESS})*(?:[/!]\S+\s+(?:{_ADDRESS}|(?:add|(?:edit|set)\s+\d+)\s+)*)?"
_QUOTED = re.compile(rf"(?:^[ \t]*|{LEAD})(?:>>>[\s\S]*|>.*)", re.MULTILINE | re.IGNORECASE)


def _own_text(typed: Any) -> str:
    return _QUOTED.sub("", typed or "")


# What an unreadable message counts as: it asks for nothing, and it may have taken an earlier request back.
WITHDRAWN = "don't switch"


def said(typed: Any, own_media: Any = (), *, forwarded: Any = False) -> tuple:
    """``MessageEvent._said`` of one platform message; a forward or a quoted block holds none of its sender's words.
    *typed* None: he typed words that cannot be told from others', so the message and its clips are a bare decline."""
    if forwarded:
        return ()
    if typed is None:
        return (Said(WITHDRAWN),)
    return (Said(_own_text(typed), tuple(os.path.basename(str(p)) for p in own_media or ())),)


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
    if words_mixed(event) or not old:
        return old and ()
    his = by is not None and by.sender_id() and str(by.sender_id()) == str(event.sender_id())
    return (*(Said("", part[1], part[2]) for part in old if part[1]), Said("\n".join(sender_words(by)) if his else ""))


def sender_words(event: Any) -> tuple:
    """The one reader of ``_said``: the sender's own words in each message of *event*, in order. ``()`` when none are
    his (a forward, a merged batch, an internal turn) and when nobody recorded them (t_21e40b88): an adapter or a
    constructor that says nothing gives no consent, and nothing reads ``event.text`` or the turn text instead."""
    return () if getattr(event, "internal", False) else _words(getattr(event, "_said", None))


def sender_typed(event: Any) -> str | None:
    """What the sender of *event* typed in it, and nothing heard in a clip: the same for the same message
    however often it is transcribed (``sent``). None when nothing is recorded as his."""
    recorded = None if getattr(event, "internal", False) else getattr(event, "_said", None)
    return "\n".join(typed for typed, _clips, _heard in recorded) if recorded else None


def _words(recorded: Any) -> tuple:
    return tuple("\n".join([*spoken, typed]).strip() for typed, _c, spoken in recorded or ())


class SteerMetadata(dict):
    """``steer_display_metadata``'s dict plus ``said``: ``(sender id, words per message)`` of each steer in the text
    that the gateway took consent words from (``run_busy._steer_consent``); None = the text was not steered through the
    gateway. ``words``, ``shared``: ``drained_words`` and ``drained_shared`` of the text. ``wakes``: the internal events
    in it. Attributes, so they are never persisted."""

    said: Any = None
    words: Any = None
    shared: bool = False
    made_of: tuple = ()    # the messages it is made of (``Sent``); empty when one was steered with no event
    contributions: tuple = ()    # ``agent.turn_author.contributions`` of its parts; empty when nobody kept them
    wakes: tuple = ()


def steered_wakes(steer: Any) -> tuple:
    """The internal events in *steer*: provenance entries, or the ``SteerMetadata`` or queued event made of them."""
    if isinstance(steer, list):
        return tuple(e[5] for e in steer if len(e) > 5 and e[5])
    return getattr(steer, "wakes", None) or getattr(steer, "_steered_wakes", ())


def leftover_said(meta: Any, source: Any) -> Any:
    """``_said`` of the turn an unread steer becomes: one ``Said`` per message of *source*'s user, so each stays its
    own."""
    steers = getattr(meta, "said", None)
    return steers if steers is None else tuple(
        Said(text) for sender, texts in steers if sender == str(getattr(source, "user_id", None)) for text in texts)


def followup_words(event: Any, meta: Any, source: Any) -> tuple:
    """``sender_words`` of a follow-up turn: its event's, else those of the leftover steer that opens it eventless."""
    return sender_words(event) if event is not None else _words(leftover_said(meta, source))


def leftover_sent(meta: Any, source: Any) -> tuple:
    """``sent`` of the turn an unread steer becomes with no event of its own."""
    return getattr(meta, "made_of", None) or (Sent(leftover_message_id(meta), words="\n".join(followup_words(None, meta, source))),)


def leftover_message_id(meta: Any) -> str | None:
    """The platform message id a leftover steer's row carries (``platform_message_id``: restart dedup and the
    chat-buy gate's ``telegram:<id>`` lookup), from its record; ``None`` when the row merged several messages."""
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if not isinstance(rec, dict) or rec.get("merged") or rec.get("message_id") is None:
        return None
    return str(rec["message_id"])


def steer_display_metadata(drained_text: Any, entries: Any, words: Any = None, shared: bool = False, parts: Any = ()) -> dict:
    """``display_metadata`` for the ONE user row a drained steer buffer becomes (t_b8fbfc54). ``entries`` are the
    gateway's provenance entries for that buffer, ``(text, internal, record)``. The row carries the record only
    when it is exactly one entry, that entry is the whole drained text and it has a record; a row built from
    several messages, or from text no entry accounts for (a steer that bypassed the gateway), carries the first
    record marked ``merged``, which approves nothing. No record on any entry: ``{}``."""
    entries = [e for e in entries or () if isinstance(e, tuple) and len(e) >= 2]
    out = SteerMetadata()
    out.said = [e[3][1:] for e in entries if len(e) > 3 and e[3]]
    out.words, out.shared, out.wakes, out.contributions = words, shared, steered_wakes(entries), contributions(parts)
    made_of = [e[6] if len(e) > 6 else () for e in entries]
    out.made_of = tuple(one for its in made_of for one in its) if all(made_of) else ()
    recs = [e[2] for e in entries if len(e) > 2 and isinstance(e[2], dict)]
    if not recs:
        return out
    rec = _stored(recs[0], str(drained_text or ""))
    whole = len(entries) == 1 and str(entries[0][0]).strip() == str(drained_text or "").strip()
    if not whole:
        rec["merged"] = True
    out[KEY] = rec
    return out


def redirect_display_metadata(text: Any, parts: Any) -> dict:
    """``steer_display_metadata`` of the row an applied redirect becomes, from the ``SteerPart`` s it joins."""
    return steer_display_metadata(text, [(part.text, False, part.record) for part in parts])


def display_metadata(event: Any, runner: Any = None, turn: Any = "") -> dict:
    """``{"inbound_record": {...}}`` for a human turn whose adapter recorded one, else ``{}``. A record
    whose ``message_id`` is not the event's (a batch that moved its id to a later message) reads merged. A caller
    outside the turn's profile scope (the receiving bot's may be another profile's) names the *runner*. *turn*: the text
    the turn runs with, which may show a number the event's own words hide.
    Any turn on a stored restart follow-up names it too (``drain_notice.followup_metadata``)."""
    from gateway.drain_notice import followup_metadata
    return {**followup_metadata(event), **_record_metadata(event, runner, turn)}


async def turn_display(event: Any, turn: Any, runner: Any, shown: Callable[..., dict]) -> dict:
    """*shown*'s metadata (``response_filters``) and the record for the row of *event*'s turn, which runs with *turn*; a
    long message's off the event loop."""
    return await off_loop_if_long([turn, getattr(event, "text", None)], runner, getattr(event, "source", None),
                                  lambda: {**shown(event, runner, turn), **display_metadata(event, runner, turn)})


def _record_metadata(event: Any, runner: Any, turn: Any) -> dict:
    if getattr(event, "internal", False):
        return {}
    meta = getattr(event, "metadata", None)
    rec = meta.get(KEY) if isinstance(meta, dict) else None
    if not isinstance(rec, dict):
        return {}
    from agent.redact_cards import holds_masked_card
    text = getattr(event, "text", None)
    around = (getattr(event, "channel_context", None), getattr(event, "reply_to_text", None), turn)
    rec = _stored(rec, text, runner, getattr(event, "source", None), around,
                  masked_before=holds_masked_card(said_words(*around, text)))
    event_id = getattr(event, "message_id", None)
    if rec.get("message_id") is not None and event_id is not None and rec["message_id"] not in (
            str(event_id), str(event_id).partition(ID_MARK)[0]):   # an edit behind a connector is still one message
        rec["merged"] = True
    return {KEY: rec}
