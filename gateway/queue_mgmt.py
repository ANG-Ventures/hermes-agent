"""Gateway ``/queue`` management: list / edit / rm / move / clear / add / run, plus the held store.

Called from both ``/queue`` entry points (busy: ``run_busy._busy_queue_command``; idle:
``run_inbound._hm_cmd_queue``). Verb parsing is shared with the CLI
(``hermes_cli/queue_verbs.py``); this module owns the gateway stores.

Stores (spec 2026-10-12_gateway-queue-management-spec.md):

* **active** — today's queue: the adapter slot ``adapter._pending_messages[key]`` (item 1, a
  run-next trigger several drains consume) + ``SessionState.conversation.queued_events``.
* **held** — ``SessionState.conversation.held_queue``. ``/stop`` moves every user item here (D14).
  No drain, rescue, or promotion path reads it; ``/queue run`` / ``/queue clear`` / a session
  boundary empty it, and so does the next human turn of the session that completes normally
  (D5, Ace 2026-11-26, Discord 1575714860740907081): ``release_on_turn_end``, called from that
  turn's own post-turn drain after its run generation proved current.

What the drain popped and no turn has claimed yet (it is being checked, or the first reply is still
being sent) is marked ``conversation.inflight_followup``; an invalidation, scope clear or cancel puts
it back: a person's item at the front of held, a wake at the front of active (``reclaim_inflight``).

Every transition logs one ``queue_mgmt item op=...`` line per item moved (``log_items``; Ace
2026-11-26, Discord 1575715843738705972) next to its summary line.

A new ``/queue <prompt>`` (and ``/queue add``) always joins the ACTIVE queue, held or not (D14,
Ace 2026-11-26, Discord 1575705667786776607): busy it runs after the current turn, idle it runs now;
held items stay held and the reply says how many. While ``held`` is non-empty the verbs (list
numbering, rm, edit, move, clear) operate on the held store; ``/queue list`` shows later active
items in a second, unnumbered section and ``/queue run`` restages oldest first: held, then those
later active items.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional, Tuple

from agent.i18n import t
from gateway import inbound_record, inbox_log
from gateway.drain_notice import EDITED, HELD, kept, stored_again, waits_in_queue
from gateway.fork_ext.restart_followups import followup_path, spool_followup
from gateway.kanban_wake_freshness import log_steer_dropped
from gateway.platforms.base_delivery_ledger import reply_still_sending
from gateway.platforms.event import MessageType
from gateway.platforms.helpers import note_inbound_settled, note_joined
from gateway.run_inbound_transcription import GatewayInboundTranscriptionMixin
from session_rules.fork_markers import steer_origin_ids
from hermes_cli.queue_verbs import QueueOp, parse_queue_payload
from hermes_time import get_timezone

logger = logging.getLogger(__name__)

_PREVIEW = 60

# Log-only: a producer re-offering one refused event every poll logged a line pair per lap
# (t_b3a7666c: 305 pairs in 24 min). Per (line, session key): the first refusal logs, then at most
# one line per window carrying the count it stood for. Delivery decisions never read this.
_REFUSAL_LOG_WINDOW_S = 60.0


def _refusal_log_suffix(runner: Any, kind: str, session_key: str) -> Optional[str]:
    """None = suppress this refusal's log line; otherwise the suffix to append ("" on the first)."""
    state = runner.__dict__.setdefault("_refusal_log_state", {})
    now = time.monotonic()
    entry = state.get((kind, session_key))
    if entry is None:
        if len(state) >= 1024:
            state.clear()
        state[(kind, session_key)] = [now, 0]
        return ""
    if now - entry[0] < _REFUSAL_LOG_WINDOW_S:
        entry[1] += 1
        return None
    suppressed, elapsed = entry[1], now - entry[0]
    entry[0], entry[1] = now, 0
    return f" ({suppressed} more refusals in {elapsed:.0f} s)" if suppressed else ""


def _refusal_log_reset(runner: Any, kind: str, session_key: str) -> None:
    """The refusal episode is over: the next refusal logs at once."""
    state = runner.__dict__.get("_refusal_log_state")
    if state:
        state.pop((kind, session_key), None)


def is_system_event(runner: Any, event: Any) -> bool:
    """Internal wakes and synthetic /goal continuations: listed, never user-editable (I3)."""
    return bool(getattr(event, "internal", False)) or runner._is_goal_continuation_event(event)


def is_person_item(runner: Any, event: Any) -> bool:
    """A person's message, or an internal item that absorbed one (``_absorbed_person_input``: the busy
    text debounce or a photo merge into an internal head). One predicate for the drain's selection,
    the steer-place markers and the overflow-eviction guard (t_1eb0a176, R5)."""
    return not is_system_event(runner, event) or bool(getattr(event, "_absorbed_person_input", False))


def select_person_first(runner: Any, key: str, adapter: Any) -> bool:
    """Move the FIRST person item, by position, to the front of the active queue; every other item
    keeps its position. This is a selection, not a sort: among a person's items position decides
    (arrival, ``/queue move``, the held release, the leftover-steer insertion), and internal items
    keep their own order. Owner's ruling (Discord 1578762217061490730, t_1eb0a176): a person's
    messages run before internal wake-ups. The slot keeps its armed state. True when it moved one."""
    items = active_items(runner, key, adapter)
    first = next((n for n, e in enumerate(items) if is_person_item(runner, e)), 0)
    if first <= 0:
        return False
    if not rewrite_active(runner, key, adapter, [items[first]] + items[:first] + items[first + 1:], arm=None):
        return False
    logger.info("queue_mgmt op=person_first session=%s from_pos=%d depth=%d", key, first + 1, len(items))
    return True


_AHEAD_OF_STEER = "_ahead_of_steer"


def _run_generation(runner: Any, key: str) -> Any:
    return getattr(getattr(runner._session_state(key), "persistent", None), "run_generation", None)


def record_steer_place(runner: Any, key: Optional[str], adapter: Any, event: Any) -> None:
    """On an accepted person steer, mark every person item queued or held at that moment: each arrived
    before the steer, so an unread leftover of it runs behind the last of them (``leftover_steer_index``).
    The mark rides the object, so ``/queue move``, the held release, the put-back and
    ``merge_user_events`` keep it. Every accepted steer records the place again: the leftover is one
    string, and behind the people queued before the LAST steer is main's order for a batch of unread
    steers (Apollo's ruling on the read's P2-2)."""
    if not key or event is None or getattr(event, "internal", False):
        return
    conversation = runner._session_state(key).conversation
    generation = _run_generation(runner, key)
    if getattr(conversation, "steer_place_recorded", False):
        clear_steer_place(runner, key, adapter)
    # Collect before recording: a failure here leaves no place recorded, and the leftover then goes
    # behind the people already queued, ahead of the wake-ups (the no-recorded-place ruling).
    ahead = [e for e in list(held_list(runner, key) or ()) + active_items(runner, key, adapter)
             if is_person_item(runner, e)]
    conversation.steer_place_recorded = True
    conversation.steer_place_generation = generation
    for e in ahead:
        try:
            setattr(e, _AHEAD_OF_STEER, True)
        except Exception:
            pass


def leftover_steer_index(runner: Any, key: Optional[str], items: list[Any], *, generation: Any = None) -> int:
    """Where an unread leftover steer goes in *items*. With a place recorded (by the ending turn's
    generation, when given): right after the last item marked by ``record_steer_place``, else 0 (the
    steer came before everything queued). With no place recorded (a steer that bypassed
    ``record_steer_place``): behind the person items already queued, ahead of the internal ones."""
    state = runner._peek_session_state(key) if key else None
    conversation = getattr(state, "conversation", None)
    recorded = bool(getattr(conversation, "steer_place_recorded", False)) and (
        generation is None or getattr(conversation, "steer_place_generation", None) == generation)
    if recorded:
        marked = [n for n, e in enumerate(items) if getattr(e, _AHEAD_OF_STEER, False)]
        return marked[-1] + 1 if marked else 0
    people = [n for n, e in enumerate(items) if is_person_item(runner, e)]
    return people[-1] + 1 if people else 0


def clear_steer_place(runner: Any, key: Optional[str], adapter: Any, generation: Any = None) -> None:
    """Every turn-end drain ends the recorded steer place. The stale-generation skip passes its
    *generation* and ends only a place its own generation recorded (#698 Prism a8fedabe6cb6): the
    current turn's place is left as it is."""
    state = runner._peek_session_state(key) if key else None
    if state is None:
        return
    if generation is not None and getattr(state.conversation, "steer_place_generation", None) != generation:
        return
    state.conversation.steer_place_recorded = False
    state.conversation.steer_place_generation = None
    for e in (list(state.conversation.held_queue or ()) + active_items(runner, key, adapter)
              + [state.conversation.inflight_followup]):
        if e is not None and getattr(e, _AHEAD_OF_STEER, False):
            try:
                setattr(e, _AHEAD_OF_STEER, False)
            except Exception:
                pass


def _voice_label(event: Any) -> str:
    """"voice message 10:52" (the profile's timezone): a voice note still waiting has no words to show."""
    label, sent = t("platform.telegram.media.kind_voice"), getattr(event, "timestamp", None)
    return f"{label} {sent.astimezone(get_timezone()):%H:%M}" if isinstance(sent, datetime) else label


def preview(event: Any) -> str:
    text = " ".join(str(inbound_record.row_content(getattr(event, "text", "") or "")).split())
    text = inbound_record.row_content(text)   # as it is shown, and before the cut
    tag = ""
    if getattr(event, "media_urls", None):
        tag = " [image]" if not text else " [+attachment]"
    if (getattr(event, "message_type", None) == MessageType.VOICE
            and text in ("", GatewayInboundTranscriptionMixin._EMPTY_TEXT_PLACEHOLDER)):
        return _voice_label(event)
    if not text:
        return tag.strip() or "[empty]"
    return f"{text[:_PREVIEW]}{'…' if len(text) > _PREVIEW else ''}{tag}"


# --------------------------------------------------------------------------- stores

def log_items(runner: Any, op: str, key: str, items: Any, *, with_preview: bool = True) -> None:
    """One line per item, so gateway.log alone answers what was held and where it went. Never raises.
    ``with_preview=False`` for the restart sweeps: they log under the launch profile's home, so a
    secondary profile's prompt text stays out of it (its hold line already carries the preview)."""
    try:
        for pos, e in enumerate(list(items or ()), 1):
            kind = "system" if is_system_event(runner, e) else "user"
            text = "-"
            if with_preview:   # redact the FULL text first: a cut can drop the delimiter a pattern needs
                from types import SimpleNamespace

                from agent.redact import redact_sensitive_text
                full = SimpleNamespace(text=redact_sensitive_text(str(getattr(e, "text", "") or "")),
                                       media_urls=getattr(e, "media_urls", None))
                text = "".join(c if c.isprintable() else "?" for c in preview(full))
            logger.info("queue_mgmt item op=%s session=%s pos=%d msg_id=%s kind=%s preview=%s",
                        op, key, pos, getattr(e, "message_id", None), kind, text)
    except Exception:
        logger.debug("queue_mgmt item log failed for %s (%s)", key, op, exc_info=True)


def drop_items(runner: Any, op: str, key: str, items: Any) -> None:
    """``log_items`` for items dropped on purpose (``/new``, ``/queue clear``, ``/queue rm``): no turn will run
    them and no transcript row will say so, so their adapter is told they are settled. An unread steer names the
    messages it was joined from only in its text. Never raises."""
    items = list(items or ())
    log_items(runner, op, key, items)
    for event in items:
        log_steer_dropped(event, f"the message it was joined to was dropped: {op}")
        try:
            if getattr(event, "message_id", None) is None and (steered := steer_origin_ids(getattr(event, "text", None))):
                event.merged_message_ids = (*steered, *getattr(event, "merged_message_ids", ()))
            note_inbound_settled(runner._delivery_adapter_for(getattr(event, "source", None)), event)
            _forget_saved(runner, event)
        except Exception:
            logger.debug("queue_mgmt settle failed for %s (%s)", key, op, exc_info=True)


# A hard kill loses both stores, and a platform that reads its chats again after a restart (Discord) then runs each
# message as first typed. So what /stop holds and what /queue edit changed is in the restart spool before the reply
# says so, and the next process takes it from there (``gateway.drain_notice``).

def _forget_saved(runner: Any, event: Any) -> None:
    """*event* is dropped, or runs without its files: no later start takes it from them."""
    files, event._followup_files = getattr(event, "_followup_files", ()), ()
    state = kept(runner)
    for path in files:
        state.in_work.pop(path, None)
        state.queued.discard(path)
        Path(path).unlink(missing_ok=True)


def _unsaved(runner: Any, key: str, adapter: Any) -> Optional[tuple[Any, str]]:
    """The next ``(event, reason)`` whose state in the queue is not on disk. Those of one store get rising times in
    their order, by which the next process restores them. A prompt ahead of an edited one is stored with it: given
    again by its platform, or stored at the stop, it would come after that one."""
    active = active_items(runner, key, adapter)
    while active and not (getattr(active[-1], "_queue_edited", False) or getattr(active[-1], "_queue_saved", None)):
        active.pop()
    for reason, events in ((HELD, held_list(runner, key) or ()), (EDITED, active)):
        last = 0.0
        for event in events:
            edited, saved = getattr(event, "_queue_edited", False), getattr(event, "_queue_saved", None)
            if is_person_item(runner, event) or (reason == EDITED and (edited or saved)):
                last = event._hermes_kept_ts = max(getattr(event, "_hermes_kept_ts", None) or time.time(), last + 2e-6)
                if edited or saved != (reason, event.text, last):
                    return event, reason
    return None


def _to_store(runner: Any, key: str, event: Any, reason: str) -> Optional[dict[str, Any]]:
    """What ``_save`` writes for *event*, as it is now; None when it cannot be stored. The new file is among the event's
    files at once: its turn can begin before the write is done, and the turn's row must name that file, or no later
    start can tell that the prompt ran."""
    since = getattr(event, "_hermes_kept_ts", None)
    call = runner._followup_to_spool(key, event, None, reason=reason)
    if call is not None:  # an edit keeps its place
        event._hermes_kept_ts = call["now"] = since or call["now"]
        call["path"] = followup_path(call["now"])
        event._followup_files = (*event._followup_files, str(call["path"]))
        call["holds"] = _holds(event)
    return call


def _holds(event: Any) -> tuple[Any, int]:
    """Changes when a message joins *event*."""
    return getattr(event, "merged_message_ids", ()), len(event.media_urls or ())


def _joined_since(runner: Any, key: str, event: Any, holds: Any, call: dict[str, Any]) -> Optional[dict[str, Any]]:
    """What to write over the file of *call* when a message joined *event* during the write; None when none did. Its turn
    may have begun, so no later save would, and on Discord that message has no file of its own."""
    path = str(call["path"])
    if path not in event._followup_files or holds == _holds(event):
        return None
    again = runner._followup_to_spool(key, event, None, reason=call["reason"])
    if again is not None:  # not a file that is only named so far
        again.update(now=call["now"], path=call["path"], holds=_holds(event),
                     replaces=tuple(p for p in again["replaces"] if p != path and Path(p).exists()))
    return again


async def _write(runner: Any, key: str, event: Any, call: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Write what ``_to_store`` gave. Returns what the file says; None when there is none."""
    written = None
    while call is not None:
        holds = call.pop("holds")
        if await asyncio.to_thread(spool_followup, **call) is None:
            break  # one written before is still whole
        written, call = call, _joined_since(runner, key, event, holds, call)
    return written


def _takes_over(runner: Any, event: Any, path: str, call: dict[str, Any]) -> bool:
    """*path* is written, with what *call* says, and the files it replaces go. False, and it goes itself, when *event*
    was dropped, joined into another or stored by the stop during the write."""
    if path not in event._followup_files:
        kept(runner).queued.discard(path)
        Path(path).unlink(missing_ok=True)
        return False
    # One that a release has named and not written yet is not there.
    event._followup_files = tuple(p for p in event._followup_files if p != path and Path(p).exists())
    stored_again(runner, event, path, call)
    return True


async def _save(runner: Any, key: str, event: Any, reason: str, call: Optional[dict[str, Any]]) -> None:
    path = str(call["path"]) if call else ""
    await note_joined(runner._delivery_adapter_for(event.source), event)
    async with kept(runner).lock:  # a load in between would take the new file for one of a dead process
        written = await _write(runner, key, event, call)
        if written is not None:
            kept(runner).queued.add(path)
    last = written or call
    text, since = (last["text"], last["now"]) if last else (event.text, getattr(event, "_hermes_kept_ts", None))
    event._queue_saved, event._queue_edited = (reason, text, since), event.text != text  # also if it failed: no retry
    if written is None:
        event._followup_files = tuple(p for p in event._followup_files if p != path)
        logger.error("queue_mgmt op=save_failed session=%s reason=%s: a hard kill would run the prompt as first typed",
                     key, reason)
        return
    if not _takes_over(runner, event, path, written):
        return
    if any(e is event for e in held_list(runner, key) or ()):
        return
    event._queue_saved = (EDITED, text, since)
    await waits_in_queue(runner, key, event)  # also when its turn has begun: the file goes once that answered it


async def save_queue(runner: Any, key: str, adapter: Any) -> None:
    """On disk when this returns: each prompt of the chat that /stop holds, and the new text of each edited one.
    Never raises."""
    try:
        async with kept(runner).queue_lock:
            while (found := _unsaved(runner, key, adapter)) is not None:
                await _save(runner, key, *found, _to_store(runner, key, *found))
    except Exception:
        logger.warning("queue_mgmt save failed for %s; a hard kill would run the prompts as first typed", key,
                       exc_info=True)


def _in_background(runner: Any, work: Any) -> None:
    """For the callers that cannot wait."""
    try:
        runner._retain_background_task(asyncio.get_running_loop().create_task(work))
    except RuntimeError:  # no loop
        work.close()


def _now_held(runner: Any, key: str, adapter: Any, events: Any) -> None:
    """/stop took *events* out of the queue: no idle chat ends them (``drain_notice._settle``), and they go to disk
    as held."""
    for path in [path for event in events for path in getattr(event, "_followup_files", ())]:
        kept(runner).in_work.pop(path, None)
    if events:
        _in_background(runner, save_queue(runner, key, adapter))


def _now_released(runner: Any, key: str, adapter: Any, events: Any, *, joined: bool = False) -> None:
    """*events* left the held store to run: one on disk is in work from here, so a later start runs it. Several joined
    into one turn (*joined*) become one file: their own would each run again beside it, and one without would be lost."""
    events = [e for e in events if getattr(e, "_followup_files", ())]
    calls = [_to_store(runner, key, e, EDITED) if len(e._followup_files) > 1 or joined else None for e in events]

    async def _mark() -> None:
        async with kept(runner).queue_lock:
            for event, call in zip(events, calls):
                if not event._followup_files or any(e is event for e in held_list(runner, key) or ()):
                    continue
                if call and str(call["path"]) not in event._followup_files:
                    continue  # ``save_queue`` stored it meanwhile
                if call:
                    await _save(runner, key, event, EDITED, call)
                else:
                    await waits_in_queue(runner, key, event)
    for event in events:
        event._queue_saved = (EDITED, event.text, None)
    if events:
        _in_background(runner, _mark())


def held_list(runner: Any, key: str) -> Optional[list[Any]]:
    state = runner._peek_session_state(key)
    return getattr(state.conversation, "held_queue", None) if state else None


def active_items(runner: Any, key: str, adapter: Any) -> list[Any]:
    slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
    items: list[Any] = []
    if isinstance(slot, dict) and slot.get(key) is not None:
        items.append(slot[key])
    items.extend(runner._overflow_queue(key) or ())
    return items


def user_depth(runner: Any, key: str, adapter: Any) -> int:
    held = held_list(runner, key) or []
    active = [e for e in active_items(runner, key, adapter) if not is_system_event(runner, e)]
    return len(held) + len(active)


def people_ahead(runner: Any, key: str, adapter: Any, event: Any) -> int:
    """Person items in the active store ahead of *event* (the drain runs people first, by position,
    so internal wakes never run before it). Held items are not counted: they wait for /queue run."""
    ahead = 0
    for e in active_items(runner, key, adapter):
        if e is event:
            return ahead
        if is_person_item(runner, e):
            ahead += 1
    return ahead


def rewrite_active(runner: Any, key: str, adapter: Any, items: list[Any], *, arm: Optional[bool] = True) -> bool:
    """Replace the active store with ``items`` in order; mutates the overflow list in place (I5b).
    Refuses, mutating nothing, when the adapter has no slot dict.

    ``arm`` decides whether item 1 goes into the adapter slot, which is a RUN-NEXT TRIGGER (the
    adapter's end-of-task drain dispatches it). ``True``: slot = item 1 (release paths, hold).
    ``None``: keep whatever the slot state was (management verbs: editing the queue must never start
    a turn on an idle session; Momus p4 RC-B). ``False``: everything into overflow."""
    slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
    if not isinstance(slot, dict):
        return False
    if arm is None:
        arm = slot.get(key) is not None
    overflow = runner._session_state(key).conversation.queued_events
    slot.pop(key, None)
    del overflow[:]
    if items and arm:
        slot[key] = items[0]
        overflow.extend(items[1:])
    else:
        overflow.extend(items)
    return True


def hold_idle_stop(runner: Any, key: str, adapter: Any, *, reply_stopped: bool) -> int:
    """The hold of a /stop that found no running turn. What a person sent while the gateway was starting
    waited for the start (or for a command replayed with it), not for a turn: it stays queued and runs. It is
    held like the rest when this /stop did cut a turn short: one whose reply was still on its way."""
    started = runner._session_state(key).persistent.last_turn_generation > 0   # else the sender is a command's
    return hold_user_items(runner, key, adapter, keep_startup_replays=not (
        reply_stopped or (started and reply_still_sending(adapter, key))))


def hold_user_items(runner: Any, key: str, adapter: Any, *, keep_startup_replays: bool = False) -> int:
    """Hold user items, plus automatic events while /stop is latched. Preserve FIFO.
    *keep_startup_replays*: people's messages replayed by the startup-restore queue stay active, armed to run."""
    # Runs inside /stop: must never raise and never lose an item. Copy into held FIRST, then strip
    # the active store; if the strip fails, roll the copy back so nothing is in both or neither.
    try:
        active = active_items(runner, key, adapter)
        paused = runner._session_state(key).conversation.automatic_turns_paused is True
        kept = [e for e in active if keep_startup_replays and is_person_item(runner, e)
                and getattr(e, "_hermes_startup_restore_replay", False) is True]
        users = [e for e in active if (paused or not is_system_event(runner, e)) and not any(e is k for k in kept)]
        if users or kept:
            held_store = runner._session_state(key).conversation.held_queue
            before = len(held_store)
            held_store.extend(users)
            if not rewrite_active(runner, key, adapter, [e for e in active if not any(e is u for u in users)]):
                del held_store[before:]
                return before
        if kept:
            kept[0]._queue_released = True   # item 1, as in restage_held: the orphan rescue must not run item 2 first
            logger.info("queue_mgmt op=startup_keep session=%s kept=%d", key, len(kept))
            log_items(runner, "startup_keep", key, kept)
        if users:
            logger.info("queue_mgmt op=hold session=%s moved=%d held=%d", key, len(users), len(held_store))
            log_items(runner, "hold", key, users)
            _now_held(runner, key, adapter, users)
        return len(held_list(runner, key) or [])
    except Exception:
        logger.warning("queue_mgmt hold failed for %s; queue left as-is", key, exc_info=True)
        return 0


async def hold_and_save(runner: Any, key: str, adapter: Any, *, reply_stopped: Optional[bool] = None) -> None:
    """``hold_user_items`` (``hold_idle_stop`` with *reply_stopped*), on disk before /stop replies that they are held."""
    if reply_stopped is None:
        hold_user_items(runner, key, adapter)
    else:
        hold_idle_stop(runner, key, adapter, reply_stopped=reply_stopped)
    await save_queue(runner, key, adapter)


def hold_leftover_steer(runner: Any, key: str, event: Any, *, generation: Any = None, front: bool = False) -> bool:
    """The one custody step for a person's unread steer taken out of a stopped turn (PR-B, t_1eb0a176):
    into held at the place recorded when the steer was accepted (``front``: the head, for an item that
    was next). When a user reset (/new, /reset) invalidated *generation*, it is dropped instead: counted
    in the reset reply while that reply is pending, else logged at WARNING. True when held. Fails
    toward keeping it: on an error it goes to the end of held."""
    try:
        state = runner._session_state(key)
        reset_gen = int(getattr(state.persistent, "user_reset_generation", 0) or 0)
        if generation is not None and reset_gen and reset_gen >= int(generation):
            drop_items(runner, "reset_drop", key, [event])
            if key in runner.__dict__.get("_queue_reset_pending", ()):
                note_reset_drop(runner, key, 1)
            else:
                logger.warning("queue_mgmt op=reset_drop_uncounted session=%s (the reset reply has gone)", key)
            return False
        held = state.conversation.held_queue
        place = 0 if front else leftover_steer_index(runner, key, list(held), generation=generation)
        held.insert(place, event)
    except Exception:
        logger.warning("queue_mgmt leftover hold failed for %s; held at the end", key, exc_info=True)
        try:
            held = runner._session_state(key).conversation.held_queue
            if not any(e is event for e in held):
                held.append(event)
        except Exception:
            logger.error("queue_mgmt leftover hold failed for %s; the steer is lost", key, exc_info=True)
            return False
    logger.info("queue_mgmt op=hold session=%s moved=1 held=%d from=leftover", key, len(held))
    log_items(runner, "hold", key, [event])
    _now_held(runner, key, None, [event])
    return True


async def hold_saved_wakes(runner, key, source):
    """Fence saved notifications before Stop releases the classic turn's slot."""
    from gateway import session_queue_hold
    authority = chat_authority(runner, source)
    if authority is None:
        return
    from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
    try:
        ref, rows = _chat_rows(runner, authority, key)
    except (AuthorityRefusal, *STORE_FAILURES):
        logger.warning('Cannot read saved wakes during Stop for %s', key, exc_info=True)
        return  # Storage trouble must not prevent the interrupt.
    live = authority.sessions.get(ref.session_id)
    queued = {row.admission_id: row.request_id for row in rows if row.author_kind == 'wake'
              and row.principal_id == 'automation:' + key and ('notice_kind' in row.payload or 'wake_digest' in row.payload)}
    if live and queued:
        live.held_requests.update(queued.values())
        live.hold_stops += 1
        await session_queue_hold.store_hold(authority, ref, queued)


def _restore_freshness(runner, event):
    # Automation restore rebuilds routing metadata. Read only freshness data
    # from the current execution's receipt, never from a sender-supplied id.
    from gateway.session_ingress import executing_session
    live = executing_session.get()
    if live is None:
        return
    authority = chat_authority(runner, event.source)
    if authority is None:
        return
    claim = authority.claimed.get(live.event_stream.execution.get('admission_id'))
    if claim and claim.request_id == event.message_id:
        markers = claim.payload.get('wake_freshness', {})
        event.metadata.update(markers)
        # Only the claimed row can identify the exact suffix added by the durable fold.
        obligation = markers.get('kanban_wake_obligations')
        kinds = claim.payload.get('wake_kinds')
        if obligation and kinds and obligation['text'] == claim.payload.get('wake_base_text'):
            from gateway.run_busy import _with_folded_note
            footer = _with_folded_note('', kinds)
            if event.text == obligation['text'] + footer:
                event.metadata['kanban_wake_obligations'] = dict(obligation, text=event.text, saved_footer=footer)


async def gate_stopped_event(runner: Any, key: str, event: Any, adapter: Any) -> bool:
    """Park automatic arrivals after /stop; only a human turn resumes automatic work."""
    if getattr(event, 'internal', False) and getattr(event, '_admitted_before_drain', False):
        _restore_freshness(runner, event)
    state = runner._session_state(key).conversation
    if state.automatic_turns_paused is None:
        store = getattr(runner, "session_store", None)
        if store is not None:
            entry = await runner.async_session_store.lookup_by_session_key(key)
            # A concurrent /stop wins over this read.
            if state.automatic_turns_paused is None:
                state.automatic_turns_paused = bool(entry and entry.user_stopped_at is not None)
    meta = event.metadata or {}
    if (state.automatic_turns_paused is not True and getattr(event, 'internal', False)
            and (meta.get('hermes_gateway_wake') or meta.get('kanban_owner_wake')) and not event.media_urls
            and runner._session_state(key).turn.event is not event and runner._is_session_running(key)):
        from gateway.run_busy import _is_plugin_wake
        from gateway.saved_wakes import admit_busy_wake
        from gateway.session_ingress import executing_admission
        authority = chat_authority(runner, event.source)
        if (authority is not None and not executing_admission.get() and not _is_plugin_wake(event)
                and event.wake_kind != 'plugin' and await admit_busy_wake(authority, key, event, adapter)):
            return True
    if state.automatic_turns_paused is not True:
        return False
    if is_system_event(runner, event):
        state.held_queue.append(event)
        logger.info("queue_mgmt op=hold_wake session=%s held=%d", key, len(state.held_queue))
        log_items(runner, "hold_wake", key, [event])
        return True
    if event.get_command():
        return False
    # Clear durable intent before releasing events. While this await is pending the human sits in
    # the held store, so whatever invalidates the generation meanwhile disposes of it like any other
    # queued item: a newer /stop keeps it held, /queue run restages it (FIFO) for a fresh turn,
    # /new|/reset drops and counts it (D21). The caller's turn must then end: its session_entry
    # predates the invalidation and must never reach the model.
    generation = runner._session_state(key).persistent.run_generation
    state.held_queue.append(event)
    try:
        await runner.async_session_store.clear_user_stopped(key, generation=generation)
    except BaseException:
        # Only reclaim the human if nothing invalidated the generation meanwhile; a newer /stop
        # (or /queue run, /new) owns the held store now and disposes of it.
        if runner._session_state(key).persistent.run_generation == generation:
            _unpark(runner, key, event)
        raise
    if runner._session_state(key).persistent.run_generation != generation:
        logger.info("queue_mgmt op=resume_invalidated session=%s", key)
        if any(e is event for e in held_list(runner, key) or ()):
            log_items(runner, "hold", key, [event], with_preview=False)   # still held (a /queue verb that moved it logs its own line)
        return True
    if not _unpark(runner, key, event):
        return True  # a /queue verb removed or rewrote it meanwhile; that verb owns it now
    state = runner._session_state(key).conversation
    wakes = [e for e in state.held_queue if is_system_event(runner, e)]
    if wakes and not rewrite_active(runner, key, adapter, active_items(runner, key, adapter) + wakes):
        raise RuntimeError("Cannot resume held notifications: adapter queue unavailable")
    state.held_queue[:] = [e for e in state.held_queue if not is_system_event(runner, e)]
    log_items(runner, "resume_wake", key, wakes, with_preview=False)
    state.automatic_turns_paused = False
    return False


def _unpark(runner: Any, key: str, event: Any) -> bool:
    """Remove ``event`` (by identity) from the held store; False when it is no longer there."""
    held = runner._session_state(key).conversation.held_queue
    for i, e in enumerate(held):
        if e is event:
            del held[i]
            _now_released(runner, key, None, [event])
            return True
    return False


# Pop-to-claim span (Apollo send-back on PR 573, Prism 50373862d991): the post-turn drain pops the
# next item, then awaits its check and the first reply's delivery before the follow-up turn claims it.
# Meanwhile the event is in no store, so it is marked here; any generation invalidation (/stop, /new,
# /queue run busy, lease reject), a scope clear or a cancelled task puts it back (``reclaim_inflight``).

def mark_inflight(runner: Any, key: str, event: Any, *, generation: Any = None) -> bool:
    """The ONE record of a popped, unclaimed follow-up (Apollo ruling on PR 573): an event sets it, None
    clears it. Nothing is written on the event. With *generation* (the writer's run generation) a stale
    writer writes nothing, so it cannot clear a successor's record (PR-B). An item already marked when
    another is written is put back first and logged at ERROR. True on a write. Never raises."""
    try:
        if generation is not None and not runner._is_session_run_current(key, generation):
            return False
        state = runner._session_state(key).conversation
        old = getattr(state, "inflight_followup", None)
        if event is not None and old is not None and old is not event:
            logger.error("queue_mgmt op=invariant_violation session=%s: the in-flight mark held another "
                         "item; putting it back", key)
            reclaim_inflight(runner, key)
        state.inflight_followup = event
        return True
    except Exception:
        logger.debug("queue_mgmt inflight mark failed for %s", key, exc_info=True)
        return False


def claim_inflight(runner: Any, key: str, event: Any) -> bool:
    """The follow-up turn takes ``event``: True only when the mark IS this event (then cleared). A
    reclaim cleared the mark, so a reclaimed event is refused and never runs twice."""
    state = runner._peek_session_state(key)
    if state is None or getattr(state.conversation, "inflight_followup", None) is not event:
        return False
    state.conversation.inflight_followup = None
    return True


def reclaim_inflight(runner: Any, key: str, *, only: Any = None) -> int:
    """Clear the mark and put that event back: a person's at the FRONT of held (a merged release goes back
    as the one merged item it is), unless held already has it; a system event at the queue's front, since its
    producer never retries (#114456), where /stop then holds it with the rest. ``only`` limits it to that
    event. Returns 1 or 0. Never raises."""
    try:
        state = runner._peek_session_state(key)
        event = getattr(state.conversation, "inflight_followup", None) if state else None
        if event is None or (only is not None and event is not only):
            return 0
        state.conversation.inflight_followup = None
        if is_system_event(runner, event):
            runner._requeue_event_at_front(key, event, runner._delivery_adapter_for(event.source))
            return 1
        held = state.conversation.held_queue
        if any(h is event for h in held):
            return 0
        event._queue_released = False
        held.insert(0, event)
        logger.info("queue_mgmt op=hold session=%s moved=1 held=%d from=inflight", key, len(held))
        log_items(runner, "hold", key, [event])
        _now_held(runner, key, None, [event])
        return 1
    except Exception:
        logger.warning("queue_mgmt inflight reclaim failed for %s", key, exc_info=True)
        return 0


# --------------------------------------------------------------------------- verbs

def _store_for_verbs(runner: Any, key: str, adapter: Any) -> tuple[str, list[Any]]:
    held = held_list(runner, key)
    if held:
        return "held", list(held)
    return "active", active_items(runner, key, adapter)


def _write_store(runner: Any, key: str, adapter: Any, which: str, items: list[Any]) -> bool:
    if which == "held":
        held = runner._session_state(key).conversation.held_queue
        del held[:]
        held.extend(items)
        return True
    return rewrite_active(runner, key, adapter, items, arm=None)


def chat_authority(runner, source):
    from gateway.run_busy import chat_queue_in_process
    from gateway.session_authorities import active_authority
    if source is None or chat_queue_in_process(runner, source):
        return None
    return active_authority(runner)


def _chat_rows(runner, authority, key):
    from gateway.session_contract import SessionRef
    from gateway.session_queue_hold import in_claim_order
    owner = authority.logical_owner(runner.session_store.peek_session_id(key))
    ref = SessionRef(authority.profile_id, owner)
    rows = authority.persistence.admissions.list(session_id=owner) if owner else []
    return ref, in_claim_order(row for row in rows if row.status == 'queued' and
                               (row.payload.get('native_text_v1') or {}).get('route') == key)


def _chat_item(row, source):
    from types import SimpleNamespace
    native = row.payload['native_text_v1']
    sent = native.get('timestamp')
    return SimpleNamespace(text=row.payload['text'], source=source, media_urls=native.get('media'),
                           message_type=MessageType(native.get('message_type', 'text')),
                           timestamp=datetime.fromisoformat(sent) if sent else None,
                           message_id=row.request_id, internal=not row.principal_id.startswith('messaging:')
                           or 'automation' in native or 'webhook_delivery' in native
                           or row.author_kind not in (None, 'person'), metadata={})


def _wakes_beside_held(runner, key, adapter, which):
    """``_store_for_verbs`` leaves the active items out while something is held. Here they are wakes with no saved
    sender, which no verb changes: shown, not numbered."""
    waiting = active_items(runner, key, adapter) if which == 'held' else []
    if not waiting:
        return ''
    return '\n' + '\n'.join([t('gateway.queue.active_after_held', count=len(waiting)),
                             *(f'  · {preview(e)}' for e in waiting)])


def _manage_chat(runner, authority, op, key, by, adapter):
    """The verbs over the whole queue of a chat with a saved one: first what this process holds (/stop's
    held steers, wakes with no saved sender), then the saved rows. One numbering; ``apply_management``
    itself edits, removes and moves the in-process items."""
    from gateway.session_contract import SessionActor
    from gateway.session_ingress_media import release_admission_media
    from gateway.session_runtime_workers import track_mutation
    from agent.redact_cards import mask_user_message_content
    import asyncio
    ref, rows = _chat_rows(runner, authority, key)
    which, local = _store_for_verbs(runner, key, adapter)
    items = local + [_chat_item(row, by.source) for row in rows]
    rows = [None] * len(local) + rows
    if op.kind == 'list' or (op.kind == 'rm' and op.index is None):
        live = authority.sessions.get(ref.session_id)
        stopped = bool(rows and live and all((which == 'held' if row is None else row.request_id in live.held_requests)
                                             for row in rows))
        listing = _format_items(runner, key, adapter, 'held' if stopped else 'active', items)
        if not stopped:
            listing += _wakes_beside_held(runner, key, adapter, which) + held_note(runner, key)
        return listing + ('\n' + t('gateway.queue.rm_pick') if items and op.kind == 'rm' else '')
    if not rows and op.kind == 'clear':
        return t('gateway.queue.empty')
    idx = op.index or 0
    if op.kind != 'clear' and not 1 <= idx <= len(items):
        return t('gateway.queue.item_not_found', index=idx, size=len(items))
    actor = SessionActor('messaging-control', authority.profile_id, frozenset({'session:control'}), 'queue')
    authority.authorize(actor, ref, 'session:control')
    store = authority.persistence
    if op.kind in ('clear', 'rm'):
        if op.kind == 'rm' and items[idx - 1].internal:
            return t('gateway.queue.refused_system', index=idx)
        targets = [(row, item) for i, (row, item) in enumerate(zip(rows, items), 1)
                   if row is not None and not item.internal and (op.kind == 'clear' or i == idx)]
        for row, item in targets:
            saved = store.admissions.cancel(epoch=authority.epoch, admission_id=row.admission_id)
            if saved.outcome != 'cancelled':
                return t('gateway.queue.unavailable')
            authority._settle_cancelled(ref, row.admission_id)
            track_mutation(authority, asyncio.to_thread(release_admission_media, store, row.admission_id))
            drop_items(runner, op.kind, key, [item])
        if op.kind == 'rm':
            return t('gateway.queue.removed', index=idx, preview=preview(items[idx - 1]))
        kept = [e for e in local if is_system_event(runner, e)]
        dropped = [e for e in local if not is_system_event(runner, e)]
        if dropped and not _write_store(runner, key, adapter, which, kept):
            return t('gateway.queue.unavailable')
        drop_items(runner, 'clear', key, dropped)
        count = len(targets) + len(dropped)
        if not count:
            return t('gateway.queue.empty')
        return t('gateway.queue.cleared_one' if count == 1 else 'gateway.queue.cleared_other', count=count)
    row = rows[idx - 1]
    if op.kind == 'edit':
        if not op.text:
            return t('gateway.queue.usage_edit')
        refused = _refuse_system(runner, items, idx) or refuse_command_prompt(op.text)
        if refused:
            return refused
        sender = row.payload['native_text_v1']['source'].get('user_id')
        if sender != by.source.user_id:
            # Replaying another sender's envelope would attribute the edit to them.
            return t('gateway.queue.unavailable')
        if authority.sessions[ref.session_id].mutation_lock.locked():
            # A batch preflight may already hold the old text under this admission id.
            return t('gateway.queue.unavailable')
        item = items[idx - 1]
        item.text = mask_user_message_content(op.text)
        store.admissions.replace_queued_text(epoch=authority.epoch, session_id=ref.session_id,
                                             admission_id=row.admission_id, text=item.text)
        authority._publish_pending(ref)
        return t('gateway.queue.updated', index=idx, preview=preview(item)) + (
            t('gateway.queue.attachment_kept') if item.media_urls else '')
    if op.to is None:
        return t('gateway.queue.usage_move')
    if not len(local) < op.to <= len(rows):  # an item never changes store
        return t('gateway.queue.move_out_of_range', size=len(rows))
    if refused := _refuse_system(runner, items, idx, op.to):
        return refused
    rows.pop(idx - 1)
    before = rows[op.to - 1].admission_id if op.to <= len(rows) else None
    if not store.turn_facts.move(admission_id=row.admission_id, before=before):
        return t('gateway.queue.unavailable')
    authority._publish_pending(ref)
    return t('gateway.queue.moved', source=idx, destination=op.to)


def format_list(runner: Any, key: str, adapter: Any) -> str:
    return _format_items(runner, key, adapter, *_store_for_verbs(runner, key, adapter))


def _format_items(runner, key, adapter, which, items):
    if not items:
        return t("gateway.queue.empty")
    header = t("gateway.queue.held_header" if which == "held" else "gateway.queue.list_header", count=len(items))
    lines = [header]
    for i, ev in enumerate(items, 1):
        key_ = "gateway.queue.item_system" if is_system_event(runner, ev) else "gateway.queue.item"
        lines.append(t(key_, index=i, preview=preview(ev)))
    if which == "held":
        later = active_items(runner, key, adapter)
        if later:
            lines.append(t("gateway.queue.active_after_held", count=len(later)))
            lines.extend(f"  · {preview(e)}" for e in later)
    lines.append(t("gateway.queue.list_footer"))
    return "\n".join(lines)


def _refuse_system(runner: Any, items: list[Any], *indices: int) -> Optional[str]:
    for idx in indices:
        if 1 <= idx <= len(items) and is_system_event(runner, items[idx - 1]):
            return t("gateway.queue.refused_system", index=idx)
    return None


def _retype(ev: Any, text: str, by: Any) -> None:
    from agent.redact_cards import mask_user_message_content
    if ev.message_id is None and (steered := steer_origin_ids(ev.text)):
        # Only the old text named them.
        ev.message_id, ev.merged_message_ids = steered[0], (*steered, *getattr(ev, "merged_message_ids", ()))
    ev.text = mask_user_message_content(text)  # D19: text only; attachments stay
    ev._queue_edited = True  # on disk before the reply (``manage``)
    ev._said = inbound_record.retyped(ev, by)   # session_model consent reads the edit
    ev._written = ()
    inbound_record.mark_edited(ev)


async def manage(runner: Any, op: QueueOp, key: str, adapter: Any, by: Any) -> str:
    """``apply_management`` for a chat: what it changed is on disk before the reply says so."""
    reply = apply_management(runner, op, key, adapter, by=by)
    await save_queue(runner, key, adapter)
    return reply


def apply_management(runner: Any, op: QueueOp, key: str, adapter: Any, by: Any = None) -> str:
    """list / rm / edit / move / clear / help. Returns the reply (always non-empty, I4). *by* is the message that
    carried the verb: whose words an edit is (``inbound_record.retyped``)."""
    authority = chat_authority(runner, getattr(by, 'source', None))
    in_process = op.index is not None and 1 <= op.index <= len(_store_for_verbs(runner, key, adapter)[1])
    if authority is not None and op.kind in ('list', 'clear', 'rm', 'edit', 'move') and not in_process:
        try:
            return _manage_chat(runner, authority, op, key, by, adapter)
        except Exception:
            logger.warning('Durable queue command failed for %s', key, exc_info=True)
            return t('gateway.queue.unavailable')
    if op.kind == "list":
        return format_list(runner, key, adapter)
    if op.kind == "help":
        return t("gateway.queue.help")
    if op.kind == "rm" and op.index is None:
        # Bare `/queue rm`: show what can be removed, change nothing (Ace 2026-10-18).
        listing = format_list(runner, key, adapter)
        _which, _items = _store_for_verbs(runner, key, adapter)
        return listing if not _items else listing + "\n" + t("gateway.queue.rm_pick")
    which, items = _store_for_verbs(runner, key, adapter)
    before = len(items)
    if op.kind == "clear":
        kept = [e for e in items if is_system_event(runner, e)]
        dropped = before - len(kept)
        if not _write_store(runner, key, adapter, which, kept):
            return t("gateway.queue.unavailable")
        logger.info("queue_mgmt op=clear session=%s store=%s depth_before=%d depth_after=%d", key, which, before, len(kept))
        drop_items(runner, "clear", key, [e for e in items if not is_system_event(runner, e)])
        if not dropped:
            return t("gateway.queue.empty")
        return t("gateway.queue.cleared_one" if dropped == 1 else "gateway.queue.cleared_other", count=dropped)
    idx = op.index or 0
    if not 1 <= idx <= before:
        return t("gateway.queue.item_not_found", index=idx, size=before)
    if op.kind == "rm":
        refused = _refuse_system(runner, items, idx)
        if refused:
            return refused
        removed = items.pop(idx - 1)
        if not _write_store(runner, key, adapter, which, items):
            return t("gateway.queue.unavailable")
        logger.info("queue_mgmt op=rm session=%s store=%s depth_before=%d depth_after=%d", key, which, before, len(items))
        drop_items(runner, "rm", key, [removed])
        return t("gateway.queue.removed", index=idx, preview=preview(removed))
    if op.kind == "edit":
        if not op.text:
            return t("gateway.queue.usage_edit")
        refused = _refuse_system(runner, items, idx) or refuse_command_prompt(op.text)
        if refused:
            return refused
        if which == "active" and not isinstance(getattr(adapter, "_pending_messages", None), dict):
            return t("gateway.queue.unavailable")   # check storage before mutating the shared event
        ev = items[idx - 1]
        kept_media = bool(getattr(ev, "media_urls", None))
        try:
            _retype(ev, op.text, by)
        except Exception:
            return t("gateway.queue.unavailable")
        if not _write_store(runner, key, adapter, which, items):
            return t("gateway.queue.unavailable")
        logger.info("queue_mgmt op=edit session=%s store=%s index=%d", key, which, idx)
        reply = t("gateway.queue.updated", index=idx, preview=preview(ev))
        return reply + (t("gateway.queue.attachment_kept") if kept_media else "")
    if op.kind == "move":
        if op.to is None:
            return t("gateway.queue.usage_move")
        dst = op.to
        if not 1 <= dst <= before:
            return t("gateway.queue.move_out_of_range", size=before)
        refused = _refuse_system(runner, items, idx, dst)
        if refused:
            return refused
        items.insert(dst - 1, items.pop(idx - 1))
        if not _write_store(runner, key, adapter, which, items):
            return t("gateway.queue.unavailable")
        logger.info("queue_mgmt op=move session=%s store=%s from=%d to=%d", key, which, idx, dst)
        return t("gateway.queue.moved", source=idx, destination=dst)
    return t("gateway.queue.help")


def refuse_command_prompt(text: str) -> Optional[str]:
    """Refuse text the idle dispatch would not run as a prompt: queued, it would reach that dispatch at
    dequeue and run as a command (the run_turn safety net only catches an exact registry word)."""
    from gateway.platforms.event import idle_command_word
    word = idle_command_word(text)
    return t("gateway.queue.refused_command", command=word) if word else None


def cap_reply(runner: Any, key: str, adapter: Any, *, authority=None) -> Optional[str]:
    cap = runner._BUSY_QUEUE_MAX_PENDING  # the one cap: GatewayRunner class constant (gateway/run.py)
    depth = (user_depth(runner, key, adapter) if authority is None else
             sum(row.principal_id.startswith('messaging:') for row in _chat_rows(runner, authority, key)[1]))
    if depth >= cap:
        logger.warning("queue_mgmt op=add session=%s refused: at cap (%d)", key, cap)
        return t("gateway.queue.cap_reached", cap=cap)
    return None


def held_note(runner: Any, key: str) -> str:
    """D14 (Ace 2026-11-26): a new /queue item goes to the active queue; this line tells the user
    the older held prompts are still waiting. Counts user items only; empty when none is held."""
    count = sum(1 for e in held_list(runner, key) or () if not is_system_event(runner, e))
    return ("\n" + t("gateway.queue.still_held", count=count)) if count else ""


MERGE_SEPARATOR = "\n\n"


def release_mode(runner: Any) -> str:
    """``display.queue_release_mode``: ``per_item`` (each released prompt is its own turn) or
    ``merged`` (every released prompt joins ONE turn). Anything else reads as ``per_item``."""
    mode = getattr(runner, "_queue_release_mode", "per_item")
    return "merged" if mode == "merged" else "per_item"


def merge_user_events(events: list[Any]) -> Any:
    """One event carrying every user prompt of ``events`` in order (follow-up spec D3): texts joined
    by a blank line, media concatenated, the FIRST item's identity/reply anchor kept. The merged
    event is a shallow copy of the first item (source/thread metadata survive) with fresh media
    lists, so ``events`` stay untouched until the caller commits the rewrite."""
    head = copy.copy(events[0])
    head.media_urls = list(getattr(head, "media_urls", None) or [])
    head.media_types = list(getattr(head, "media_types", None) or [])
    if hasattr(head, "media_text_inlined"):
        head.media_text_inlined = list(head.media_text_inlined or [])
    # The derived STT cache describes the head alone and dispatch prefers it over ``text``: drop it
    # so the merged turn re-derives from every item (same rule as the adapter merge in base.py).
    for attr in ("_gateway_pending_stt_text", "_gateway_pending_stt_transcripts"):
        head.__dict__.pop(attr, None)
    if len(events) > 1:
        inbound_record.mark_merged(head, *events[1:])   # t_118d31b1 / Prism 7fb14e749eb2: no longer one message
        head._leftover_steer = False       # a merged copy is prepared like any message (F1, #698)
        if any(getattr(e, _AHEAD_OF_STEER, False) for e in events):
            setattr(head, _AHEAD_OF_STEER, True)   # one merged item came before the steer: the copy did
    for e in events[1:]:
        if getattr(e, "media_urls", None):
            head.media_urls.extend(e.media_urls)
            head.media_types.extend(getattr(e, "media_types", []) or [])
            if hasattr(head, "media_text_inlined"):
                head.media_text_inlined.extend(getattr(e, "media_text_inlined", []) or [])
        if hasattr(head, "absorb_reply_expected"):
            try:
                head.absorb_reply_expected(e)
            except Exception:
                pass
    texts = [str(getattr(e, "text", "") or "").strip() for e in events]
    head.text = MERGE_SEPARATOR.join(t for t in texts if t)   # after mark_merged, which reads each event's own text
    return head


def restage_held(runner: Any, key: str, adapter: Any, *, trigger: str = "queue_run") -> Optional[int]:
    """Move held items back into the active store (slot = item 1) and return the user-item count
    released. The adapter's existing end-of-task / post-command drain is the ONLY dispatcher
    (spec D16/I9: single door); this function never starts a task. None = no slot storage.

    Under ``display.queue_release_mode: merged`` every released user item becomes ONE event (one
    turn, one answer); system events keep their own turns, BEHIND the user items (owner's ruling,
    Discord 1578762217061490730, t_1eb0a176: a person's messages run before internal wake-ups; a
    wake parked after /stop used to run first on every /queue run). The armed head carries
    ``_queue_released`` so the inbound FIFO rescue never reorders the rest ahead of it (D1)."""
    held = held_list(runner, key)
    active = active_items(runner, key, adapter)
    combined = list(held or []) + active
    # The pick's predicate (R5): an absorbed wake is released in its place among the people.
    system = [e for e in combined if not is_person_item(runner, e)]
    users = [e for e in combined if is_person_item(runner, e)]
    if not users and not system:
        return 0
    released = len(users) + len(system)
    # t_fae510f4 (operator 2026-12-07 19:53): released system items run as ONE [wake digest] turn per
    # destination, behind the people, not one turn each (33 held -> 1 user turn + 32 wake turns).
    from gateway.run_busy import digest_released_wakes
    system = digest_released_wakes(system)
    # Merged mode merges the set main merges: the plain person items. An absorbed wake keeps its own
    # turn ahead of the plain people in every mode, as on main (independent read 2, P1-1: after a
    # lift it sits in active, behind held people). A held leftover steer merges like any person item:
    # the merged copy is prepared (merge_user_events).
    absorbed = [e for e in users if is_system_event(runner, e)]
    plain = [e for e in users if not is_system_event(runner, e)]
    merged = release_mode(runner) == "merged" and len(plain) > 1
    people = list(users)
    users = absorbed + ([merge_user_events(plain)] if merged else plain)
    marked = [e for e in users if not is_system_event(runner, e)]
    for e in marked:
        try:
            e._queue_released = True
        except Exception:
            pass
    if not rewrite_active(runner, key, adapter, users + system, arm=True):
        for e in marked:
            try:
                e._queue_released = False
            except Exception:
                pass
        return None
    if held:
        del held[:]
    for event in plain if merged else ():
        event._followup_files = ()  # the joined one has them
    logger.info("queue_mgmt op=release session=%s released=%d mode=%s armed=%d trigger=%s", key, released,
                release_mode(runner), len(system) + len(users), trigger)
    log_items(runner, "release", key, people + system)
    _now_released(runner, key, adapter, users, joined=merged)
    if merged:
        # Prism da666476e0b3: the merged turn carries only the head's id; one line per absorbed message.
        for e in plain[1:]:
            inbox_log.log_disposition("merged-into-head", key, e, path="held_release_merged",
                                      into=getattr(plain[0], "message_id", None))
    return released


def release_on_turn_end(runner: Any, key: str, adapter: Any) -> int:
    """D5 (Ace 2026-11-26, Discord 1575714860740907081): the next completed human turn releases the
    held store through ``restage_held`` (same writer as ``/queue run``), oldest first; that turn's
    own post-turn drain then dispatches item 1. The caller has already checked the turn's run
    generation is current, its reply was produced and a human started it. Nothing to release while
    automatic work is paused or when only ``[system]`` items are held. Never raises."""
    try:
        state = runner._peek_session_state(key)
        if state is None or state.conversation.automatic_turns_paused is True:
            return 0
        if not any(not is_system_event(runner, e) for e in state.conversation.held_queue):
            return 0
        return restage_held(runner, key, adapter, trigger="turn_end") or 0
    except Exception:
        logger.warning("queue_mgmt turn-end release failed for %s; items stay held", key, exc_info=True)
        return 0


async def _release_chat(runner, authority, key):
    from gateway import session_queue_hold
    from gateway.session_contract import SessionActor
    from gateway.session_runtime_workers import tracked_write
    ref, rows = _chat_rows(runner, authority, key)
    if not rows:
        return 0
    actor = SessionActor('messaging-control', authority.profile_id, frozenset({'session:control'}), 'queue')
    authority.authorize(actor, ref, 'session:control')
    stops = authority.sessions[ref.session_id].hold_stops
    def released(stored):
        if not session_queue_hold.release(authority, ref, stops=stops, stored=stored):
            authority._schedule(ref)
    await tracked_write(authority, lambda: authority.persistence.admissions.release_queue_hold(
        epoch=authority.epoch, session_id=ref.session_id, asked=True), released, ordered=True)
    return len(rows)


async def release(runner: Any, key: str, source: Any, adapter: Any, *, busy: bool) -> str:
    """``/queue run``: busy → interrupt the turn (which holds everything first), then restage; idle →
    restage. The running/command task's own drain then dispatches item 1 under a new generation."""
    if busy:
        from gateway.run import _INTERRUPT_REASON_STOP
        await runner._interrupt_and_clear_session(
            key, source, interrupt_reason=_INTERRUPT_REASON_STOP, invalidation_reason="queue_run")
    state = runner._session_state(key).conversation
    async def lookup_stop_state():
        entry = await runner.async_session_store.lookup_by_session_key(key)
        return bool(entry and entry.user_stopped_at is not None)
    generation = runner._session_state(key).persistent.run_generation
    if state.automatic_turns_paused is None and getattr(runner, "session_store", None) is not None:
        paused = await lookup_stop_state()
        if runner._session_state(key).persistent.run_generation != generation:
            return t("gateway.queue.unavailable")
        state.automatic_turns_paused = paused
    if state.automatic_turns_paused is True:
        await runner.async_session_store.clear_user_stopped(key, generation=generation)
        if runner._session_state(key).persistent.run_generation != generation:
            return t("gateway.queue.unavailable")
    authority = chat_authority(runner, source)
    if authority is None:
        count = restage_held(runner, key, adapter)
    else:
        try:
            count = await _release_chat(runner, authority, key)
            if runner._session_state(key).persistent.run_generation != generation:
                return t('gateway.queue.unavailable')
            if state.held_queue:
                restaged = restage_held(runner, key, adapter)
                if restaged is None:
                    return t('gateway.queue.unavailable')
                count += restaged
        except Exception:
            logger.warning('Queue release failed for %s', key, exc_info=True)
            return t('gateway.queue.unavailable')
    if count is not None:
        state.automatic_turns_paused = False
    if count is None:
        return t("gateway.queue.unavailable")
    if not count:
        return t("gateway.queue.empty")
    return t("gateway.queue.released_interrupting" if busy else "gateway.queue.released", count=count)


def held_notice(runner: Any, items: list[Any]) -> str:
    """The held count, then each held message by name, numbered as in ``/queue list``; the automatic
    items share one line."""
    lines = [t("gateway.stop.queue_held", count=len(items))]
    lines += [t("gateway.queue.item", index=i, preview=preview(e)) for i, e in enumerate(items, 1)
              if is_person_item(runner, e)]
    if system := len(items) + 1 - len(lines):
        lines.append(f"[system] × {system}")
    return "\n".join(lines)


def stop_reply_suffix(runner: Any, key: str, adapter: Any, source=None) -> str:
    """Appended to every /stop reply: the held-count reminder (D12), or, with
    ``display.stop_releases_queue`` on (D17), restage so /stop's own tail drain releases them.
    Part of the /stop reply: never raises (an empty suffix beats a failed /stop)."""
    try:
        held = held_list(runner, key) or []
        if runner._session_state(key).conversation.automatic_turns_paused is True:
            if (authority := chat_authority(runner, source)) is not None:
                ref, rows = _chat_rows(runner, authority, key)
                held = held + [_chat_item(r, source) for r in rows
                               if r.request_id in authority.sessions[ref.session_id].held_requests]
            # A person's message still queued starts right after this reply, and it resumes the automatic work.
            runs = sum(is_person_item(runner, e) for e in active_items(runner, key, adapter))
            return "\n" + (t("gateway.stop.queue_released", count=runs) if runs else
                           "Automatic work is paused. Send a message or /queue run to resume.") + (
                "\n" + held_notice(runner, held) if held else "")
        if not held:
            return ""
        if (getattr(runner, "_stop_releases_queue", False) is True
                and runner._session_state(key).conversation.automatic_turns_paused is not True):
            count = restage_held(runner, key, adapter, trigger="stop")
            if count:
                return "\n" + t("gateway.stop.queue_released", count=count)
        return "\n" + held_notice(runner, held_list(runner, key) or [])
    except Exception:
        logger.warning("queue_mgmt stop suffix failed for %s", key, exc_info=True)
        return ""


# Session boundaries (spec D21): automatic resets carry held items; user resets drop and report them.
# ``handoff_moved``: the session left this topic for another one; what waits here is kept, not dropped.
AUTO_RESET_REASONS = frozenset({"auto_reset", "compression_exhausted_reset", "handoff_moved"})
USER_RESET_REASONS = frozenset({"session_reset", "resume"})


def note_reset_drop(runner: Any, key: str, count: int) -> None:
    """Record items a user reset dropped (reported once by the reset reply). Never raises."""
    try:
        if count > 0:
            drops = runner.__dict__.setdefault("_queue_reset_drops", {})
            drops[key] = drops.get(key, 0) + count
            logger.info("queue_mgmt op=reset_drop session=%s dropped=%d", key, count)
    except Exception:
        logger.warning("queue_mgmt reset-drop note failed for %s", key, exc_info=True)


def take_reset_drop_suffix(runner: Any, key: str) -> str:
    """Consume the recorded drop count as a reply line. Never raises."""
    try:
        runner.__dict__.get("_queue_reset_pending", set()).discard(key)   # a later late leftover: logged only
        runner.__dict__.get("_queue_reset_owner", {}).pop(key, None)
        count = runner.__dict__.get("_queue_reset_drops", {}).pop(key, 0)
        return ("\n" + t("gateway.queue.dropped_on_reset", count=count)) if count else ""
    except Exception:
        logger.warning("queue_mgmt reset-drop suffix failed for %s", key, exc_info=True)
        return ""


def _current_task() -> Any:
    """The asyncio task running this reset (its note owner), or None off the loop."""
    import asyncio
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def end_reset_note(runner: Any, key: str) -> None:
    """A /new or /reset ended (PR-B F4): clear its reset-pending flag and drop count, so a failed reset cannot
    carry them into the note of the next reset. A count still set means the reply did not go out: logged at WARNING.
    A no-op after the reply took its suffix, and when another reset on this key has cleared its scope since
    (its task owns the note now: independent read 2, P3-1). Never raises."""
    try:
        owner = runner.__dict__.get("_queue_reset_owner", {}).get(key)
        if owner is not None and owner is not _current_task():
            return
        runner.__dict__.get("_queue_reset_owner", {}).pop(key, None)
        runner.__dict__.get("_queue_reset_pending", set()).discard(key)
        count = runner.__dict__.get("_queue_reset_drops", {}).pop(key, 0)
        if count:
            logger.warning("queue_mgmt op=reset_drop_uncounted session=%s count=%d (the reset failed before "
                           "its reply)", key, count)
    except Exception:
        logger.debug("queue_mgmt end_reset_note failed for %s", key, exc_info=True)


def before_scope_clear(runner: Any, key: str, reason: str) -> Optional[list[Any]]:
    """Called by ``_clear_conversation_scope`` before it resets ConversationState. Returns the held
    items to restore afterwards (automatic resets), records the drop count (user resets)."""
    # This runs inside THE conversation-boundary funnel: it must never raise, or a /new would fail
    # half-way. Any surprise (odd state shape) fails open: no carry, no count, the clear proceeds.
    try:
        reclaim_inflight(runner, key)   # the clear below would wipe the mark: count/carry it as held
        state = runner._peek_session_state(key)
        if state is None:
            return None
        held_raw = getattr(state.conversation, "held_queue", None)
        held = list(held_raw) if isinstance(held_raw, list) else []
        overflow_raw = getattr(state.conversation, "queued_events", None)
        overflow = list(overflow_raw) if isinstance(overflow_raw, list) else []
        users_overflow = [e for e in overflow if not is_system_event(runner, e)]
        if reason in USER_RESET_REASONS:   # a kept mid-turn setting is dropped by the clear: count it
            note_reset_drop(runner, key, len(held) + len(users_overflow) + len(state.conversation.deferred_settings))
            drop_items(runner, "reset_drop", key, held + users_overflow + list(state.conversation.deferred_settings))
            try:   # a stopped turn's late leftover is then dropped and counted, not held (PR-B)
                state.persistent.user_reset_generation = int(state.persistent.invalidated_run_generation)
                runner.__dict__.setdefault("_queue_reset_pending", set()).add(key)
                runner.__dict__.setdefault("_queue_reset_owner", {})[key] = _current_task()
            except Exception:
                logger.warning("queue_mgmt reset generation not recorded for %s", key, exc_info=True)
            return None
        # Automatic resets have no reply target, so they must not drop anything (D5/D21): carry the
        # held items AND any active user items into the held store. An unknown reason is treated
        # the same way (carry + WARNING) so a new boundary can never drop the queue silently.
        carried = held + users_overflow
        if reason not in AUTO_RESET_REASONS and carried:
            logger.warning("queue_mgmt op=scope_clear session=%s reason=%s (unclassified) carried %d "
                           "queued item(s) into the held store", key, reason, len(carried))
        elif users_overflow:
            logger.info("queue_mgmt op=auto_reset session=%s carried %d active item(s) into held",
                        key, len(users_overflow))
        log_items(runner, "auto_reset", key, carried)
        _now_held(runner, key, None, [e for e in carried if is_person_item(runner, e)])
        return carried or None
    except Exception:
        logger.warning("queue_mgmt before_scope_clear failed for %s (%s); clearing without carry",
                       key, reason, exc_info=True)
    return None


def waits_as_prompt(name: str, event: Any) -> bool:
    """Whether the command ``name`` only hands in a prompt that may wait for its turn: ``/queue <text>`` and
    ``/boomerang``. Until then it has not run."""
    if name != "queue":
        return name == "boomerang"
    op = classify(event)
    return not op.is_management and op.kind != "run"


def classify(event: Any) -> QueueOp:
    """Parse ``/queue <args>``. A media-carrying event with no text is a prompt, not a list (I6b)."""
    args = event.get_command_args().strip()
    if not args and getattr(event, "media_urls", None):
        return QueueOp("add", text="")
    return parse_queue_payload(args)
