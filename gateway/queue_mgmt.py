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

A user follow-up the drain popped but no turn has claimed yet (the first reply is still being sent)
is marked ``conversation.inflight_followup``; an invalidation, scope clear or cancel puts it back at
the front of held (``reclaim_inflight``, Prism 50373862d991).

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

import copy
import logging
from typing import Any, List, Optional, Tuple

from agent.i18n import t
from gateway import inbound_record, inbox_log
from hermes_cli.queue_verbs import QueueOp, parse_queue_payload

logger = logging.getLogger(__name__)

_PREVIEW = 60


def is_system_event(runner: Any, event: Any) -> bool:
    """Internal wakes and synthetic /goal continuations: listed, never user-editable (I3)."""
    return bool(getattr(event, "internal", False)) or runner._is_goal_continuation_event(event)


def is_person_item(runner: Any, event: Any) -> bool:
    """A person's message, or an internal item that absorbed one (``_absorbed_person_input``: the busy
    text debounce or a photo merge into an internal head), or a control wake from the session's parent
    (``_control_wake``, t_e47ee113: it goes where a person's message goes). One predicate for the
    drain's selection, the steer-place markers and the overflow-eviction guard (t_1eb0a176, R5)."""
    return (not is_system_event(runner, event) or bool(getattr(event, "_absorbed_person_input", False))
            or bool(getattr(event, "_control_wake", False)))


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


def leftover_steer_index(runner: Any, key: Optional[str], items: List[Any], *, generation: Any = None) -> int:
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


def preview(event: Any) -> str:
    text = " ".join(str(getattr(event, "text", "") or "").split())
    tag = ""
    if getattr(event, "media_urls", None):
        tag = " [image]" if not text else " [+attachment]"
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


def held_list(runner: Any, key: str) -> Optional[List[Any]]:
    state = runner._peek_session_state(key)
    return getattr(state.conversation, "held_queue", None) if state else None


def active_items(runner: Any, key: str, adapter: Any) -> List[Any]:
    slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
    items: List[Any] = []
    if isinstance(slot, dict) and slot.get(key) is not None:
        items.append(slot[key])
    items.extend(runner._overflow_queue(key) or ())
    return items


def is_control_only(event: Any) -> bool:
    """A parent's control wake that absorbed no person input (t_e47ee113): a person's place in the
    queue, but none of the person's slots."""
    return bool(getattr(event, "_control_wake", False)) and not getattr(event, "_absorbed_person_input", False)


def user_depth(runner: Any, key: str, adapter: Any) -> int:
    # F45 (t_e47ee113 r2): a held control wake takes no /queue slot; one that absorbed input does.
    held = [e for e in held_list(runner, key) or [] if not is_control_only(e)]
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


def rewrite_active(runner: Any, key: str, adapter: Any, items: List[Any], *, arm: Optional[bool] = True) -> bool:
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


def hold_user_items(runner: Any, key: str, adapter: Any) -> int:
    """Hold user items, plus automatic events while /stop is latched. Preserve FIFO."""
    # Runs inside /stop: must never raise and never lose an item. Copy into held FIRST, then strip
    # the active store; if the strip fails, roll the copy back so nothing is in both or neither.
    try:
        active = active_items(runner, key, adapter)
        paused = runner._session_state(key).conversation.automatic_turns_paused is True
        users = [e for e in active if paused or rides_with_people(runner, e)]
        if users:
            held_store = runner._session_state(key).conversation.held_queue
            before = len(held_store)
            held_store.extend(users)
            if not rewrite_active(runner, key, adapter, [e for e in active if not paused and not rides_with_people(runner, e)]):
                del held_store[before:]
                return before
            logger.info("queue_mgmt op=hold session=%s moved=%d held=%d", key, len(users), len(held_store))
            log_items(runner, "hold", key, users)
        return len(held_list(runner, key) or [])
    except Exception:
        logger.warning("queue_mgmt hold failed for %s; queue left as-is", key, exc_info=True)
        return 0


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
            log_items(runner, "reset_drop", key, [event])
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
    return True


async def gate_stopped_event(runner: Any, key: str, event: Any, adapter: Any) -> bool:
    """Park automatic arrivals after /stop; only a human turn resumes automatic work."""
    state = runner._session_state(key).conversation
    if state.automatic_turns_paused is None:
        store = getattr(runner, "session_store", None)
        if store is not None:
            entry = await runner.async_session_store.lookup_by_session_key(key)
            # A concurrent /stop wins over this read.
            if state.automatic_turns_paused is None:
                state.automatic_turns_paused = bool(entry and entry.user_stopped_at is not None)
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
    # A parent's control wake stays held with the people (``rides_with_people``): the human turn's
    # release restages them in arrival order (Prism 019f87bdebc3).
    wakes = [e for e in state.held_queue if not rides_with_people(runner, e)]
    if wakes and not rewrite_active(runner, key, adapter, active_items(runner, key, adapter) + wakes):
        raise RuntimeError("Cannot resume held notifications: adapter queue unavailable")
    state.held_queue[:] = [e for e in state.held_queue if rides_with_people(runner, e)]
    log_items(runner, "resume_wake", key, wakes, with_preview=False)
    state.automatic_turns_paused = False
    return False


def _unpark(runner: Any, key: str, event: Any) -> bool:
    """Remove ``event`` (by identity) from the held store; False when it is no longer there."""
    held = runner._session_state(key).conversation.held_queue
    for i, e in enumerate(held):
        if e is event:
            del held[i]
            return True
    return False


# Pop-to-claim span (Apollo send-back on PR 573, Prism 50373862d991): the post-turn drain pops the
# next user follow-up, then awaits the first reply's delivery before the follow-up turn claims it.
# Meanwhile the event is in no store, so it is marked here; any generation invalidation (/stop, /new,
# /queue run busy, lease reject), a scope clear or a cancelled task puts it back at the FRONT of held.

def rides_with_people(runner: Any, event: Any) -> bool:
    """THE one rule for which items move with the person's own messages: a person's message, or a
    control wake from the session's parent (t_e47ee113). Every step that splits the queue reads it:
    the in-flight mark (Prism 77db3921f227), the hold (busy ``/queue run``, lease reject, /stop), the
    resume of a stopped session, the turn-end release and the automatic-reset carry. So a parent wake
    is never split from the people it arrived between, and ``restage_held`` sees the arrival order."""
    return not is_system_event(runner, event) or bool(getattr(event, "_control_wake", False))


def mark_inflight(runner: Any, key: str, event: Any, *, generation: Any = None) -> bool:
    """The ONE record of a popped, unclaimed user follow-up (Apollo ruling on PR 573): a user event
    sets it, None or a system event clears it. Nothing is written on the event. With *generation* (the
    writer's run generation) a stale writer writes nothing, so it cannot clear a successor's record
    (PR-B). A person item already marked when another is written is held first (at the front, or at
    its leftover place) and logged at ERROR. True on a write. Never raises."""
    try:
        if generation is not None and not runner._is_session_run_current(key, generation):
            return False
        state = runner._session_state(key).conversation
        new = event if event is not None and rides_with_people(runner, event) else None
        old = getattr(state, "inflight_followup", None)
        if new is not None and old is not None and old is not new and is_person_item(runner, old):
            logger.error("queue_mgmt op=invariant_violation session=%s: the in-flight mark held another "
                         "person item; holding it", key)
            held = state.held_queue
            held.insert(leftover_steer_index(runner, key, list(held))
                        if getattr(old, "_leftover_steer", False) else 0, old)
            log_items(runner, "hold", key, [old])
        state.inflight_followup = new
        return True
    except Exception:
        logger.debug("queue_mgmt inflight mark failed for %s", key, exc_info=True)
        return False


def claim_inflight(runner: Any, key: str, event: Any) -> bool:
    """The follow-up turn takes ``event``: True only when the mark IS this event (then cleared). A
    reclaim cleared the mark, so a reclaimed event is refused and never runs twice. System events
    are never marked and always pass; a parent's control wake is marked like a person's message."""
    if not rides_with_people(runner, event):
        return True
    state = runner._peek_session_state(key)
    if state is None or getattr(state.conversation, "inflight_followup", None) is not event:
        return False
    state.conversation.inflight_followup = None
    return True


def reclaim_inflight(runner: Any, key: str, *, only: Any = None) -> int:
    """Clear the mark and put that event back at the FRONT of held (a merged release goes back as
    the one merged item it is), unless held already has it; ``only`` limits it to that event.
    Returns 1 or 0. Never raises."""
    try:
        state = runner._peek_session_state(key)
        event = getattr(state.conversation, "inflight_followup", None) if state else None
        if event is None or (only is not None and event is not only):
            return 0
        state.conversation.inflight_followup = None
        held = state.conversation.held_queue
        if any(h is event for h in held):
            return 0
        event._queue_released = False
        held.insert(0, event)
        logger.info("queue_mgmt op=hold session=%s moved=1 held=%d from=inflight", key, len(held))
        log_items(runner, "hold", key, [event])
        return 1
    except Exception:
        logger.warning("queue_mgmt inflight reclaim failed for %s", key, exc_info=True)
        return 0


# --------------------------------------------------------------------------- verbs

def _store_for_verbs(runner: Any, key: str, adapter: Any) -> Tuple[str, List[Any]]:
    held = held_list(runner, key)
    if held:
        return "held", list(held)
    return "active", active_items(runner, key, adapter)


def _write_store(runner: Any, key: str, adapter: Any, which: str, items: List[Any]) -> bool:
    if which == "held":
        held = runner._session_state(key).conversation.held_queue
        del held[:]
        held.extend(items)
        return True
    return rewrite_active(runner, key, adapter, items, arm=None)


def format_list(runner: Any, key: str, adapter: Any) -> str:
    which, items = _store_for_verbs(runner, key, adapter)
    if not items:
        return t("gateway.queue.empty")
    header = t("gateway.queue.held_header" if which == "held" else "gateway.queue.list_header", count=len(items))
    lines = [header]
    for i, ev in enumerate(items, 1):
        key_ = "gateway.queue.item_system" if is_system_event(runner, ev) else "gateway.queue.item"
        lines.append(t(key_, index=i, preview=preview(ev)))
    if which == "held":
        later = [e for e in active_items(runner, key, adapter) if not is_system_event(runner, e)]
        if later:
            lines.append(t("gateway.queue.active_after_held", count=len(later)))
            lines.extend(f"  · {preview(e)}" for e in later)
    lines.append(t("gateway.queue.list_footer"))
    return "\n".join(lines)


def _refuse_system(runner: Any, items: List[Any], *indices: int) -> Optional[str]:
    for idx in indices:
        if 1 <= idx <= len(items) and is_system_event(runner, items[idx - 1]):
            return t("gateway.queue.refused_system", index=idx)
    return None


def apply_management(runner: Any, op: QueueOp, key: str, adapter: Any) -> str:
    """list / rm / edit / move / clear / help. Returns the reply (always non-empty, I4)."""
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
        log_items(runner, "clear", key, [e for e in items if not is_system_event(runner, e)])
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
        log_items(runner, "rm", key, [removed])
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
            ev.text = op.text  # D19: text only; attachments stay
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
    """A queued slash command is discarded at dequeue (run_turn safety net); refuse it up front."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    word = stripped.split(None, 1)[0][1:].lower()
    if not word:
        return None
    try:
        from hermes_cli.commands import resolve_command
        if resolve_command(word):
            return t("gateway.queue.refused_command", command=word)
    except Exception:
        return None
    return None


def cap_reply(runner: Any, key: str, adapter: Any) -> Optional[str]:
    cap = getattr(runner, "_BUSY_QUEUE_MAX_PENDING", 32)
    if user_depth(runner, key, adapter) >= cap:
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


def merge_user_events(events: List[Any]) -> Any:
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
    texts = [str(getattr(e, "text", "") or "").strip() for e in events]
    head.text = MERGE_SEPARATOR.join(t for t in texts if t)
    if len(events) > 1:
        inbound_record.mark_merged(head)   # t_118d31b1 / Prism 7fb14e749eb2: no longer one message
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
    # F45 (t_e47ee113 r2): a parent's control wake keeps its place among the people ([person, parent]
    # stays [person, parent]); merged mode merges each contiguous run of plain people, never across it.
    absorbed = [e for e in users if is_system_event(runner, e) and not is_control_only(e)]
    in_order = [e for e in users if not is_system_event(runner, e) or is_control_only(e)]
    merging = release_mode(runner) == "merged"
    ordered: List[Any] = []
    merged_runs: List[List[Any]] = []
    run: List[Any] = []
    for e in in_order + [None]:
        if e is not None and not is_system_event(runner, e):
            run.append(e)
            continue
        if merging and len(run) > 1:
            ordered.append(merge_user_events(run))
            merged_runs.append(run)
        else:
            ordered.extend(run)
        run = []
        if e is not None:
            ordered.append(e)
    people = list(users)
    users = absorbed + ordered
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
    logger.info("queue_mgmt op=release session=%s released=%d mode=%s armed=%d trigger=%s", key, released,
                release_mode(runner), len(system) + len(users), trigger)
    log_items(runner, "release", key, people + system)
    for run in merged_runs:
        # Prism da666476e0b3: the merged turn carries only the head's id; one line per absorbed message.
        for e in run[1:]:
            inbox_log.log_disposition("merged-into-head", key, e, path="held_release_merged",
                                      into=getattr(run[0], "message_id", None))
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
        if not any(rides_with_people(runner, e) for e in state.conversation.held_queue):
            return 0
        return restage_held(runner, key, adapter, trigger="turn_end") or 0
    except Exception:
        logger.warning("queue_mgmt turn-end release failed for %s; items stay held", key, exc_info=True)
        return 0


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
    count = restage_held(runner, key, adapter)
    if count is not None:
        state.automatic_turns_paused = False
    if count is None:
        return t("gateway.queue.unavailable")
    if not count:
        return t("gateway.queue.empty")
    return t("gateway.queue.released_interrupting" if busy else "gateway.queue.released", count=count)


def stop_reply_suffix(runner: Any, key: str, adapter: Any) -> str:
    """Appended to every /stop reply: the held-count reminder (D12), or, with
    ``display.stop_releases_queue`` on (D17), restage so /stop's own tail drain releases them.
    Part of the /stop reply: never raises (an empty suffix beats a failed /stop)."""
    try:
        held = held_list(runner, key) or []
        if runner._session_state(key).conversation.automatic_turns_paused is True:
            return "\nAutomatic work is paused. Send a message or /queue run to resume." + (
                "\n" + t("gateway.stop.queue_held", count=len(held)) if held else "")
        if not held:
            return ""
        if (getattr(runner, "_stop_releases_queue", False) is True
                and runner._session_state(key).conversation.automatic_turns_paused is not True):
            count = restage_held(runner, key, adapter, trigger="stop")
            if count:
                return "\n" + t("gateway.stop.queue_released", count=count)
        return "\n" + t("gateway.stop.queue_held", count=len(held_list(runner, key) or []))
    except Exception:
        logger.warning("queue_mgmt stop suffix failed for %s", key, exc_info=True)
        return ""


# Session boundaries (spec D21): automatic resets carry held items; user resets drop and report them.
AUTO_RESET_REASONS = frozenset({"auto_reset", "compression_exhausted_reset"})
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


def before_scope_clear(runner: Any, key: str, reason: str) -> Optional[List[Any]]:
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
        # A parent's control wake is carried (and counted) like a person's message (Prism 91c72f6baf1e).
        users_overflow = [e for e in overflow if rides_with_people(runner, e)]
        if reason in USER_RESET_REASONS:
            note_reset_drop(runner, key, len(held) + len(users_overflow))
            log_items(runner, "reset_drop", key, held + users_overflow)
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
        return carried or None
    except Exception:
        logger.warning("queue_mgmt before_scope_clear failed for %s (%s); clearing without carry",
                       key, reason, exc_info=True)
    return None


def classify(event: Any) -> QueueOp:
    """Parse ``/queue <args>``. A media-carrying event with no text is a prompt, not a list (I6b)."""
    args = event.get_command_args().strip()
    if not args and getattr(event, "media_urls", None):
        return QueueOp("add", text="")
    return parse_queue_payload(args)
