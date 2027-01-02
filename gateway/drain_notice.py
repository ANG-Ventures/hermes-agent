"""What a draining gateway answers to a message it does not run, and the care of what it stores instead
(``gateway.fork_ext.restart_followups``): a stored message's file is deleted when the message is answered.

All of that applies only where ``gateway_restart_notification`` is false (``restart_notices_off``). What it says
about ``_update_files`` is for ``gateway.update_files``, a switch of its own."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from gateway.platforms.base import EphemeralReply
from gateway.platforms.helpers import note_inbound_settled, note_joined

logger = logging.getLogger(__name__)


def drain_notice(runner: Any, event: Any, key: str) -> Optional[EphemeralReply]:
    """The ``gateway.busy.<key>`` notice for a person; nothing for an internal turn.

    Ephemeral (with no auto-delete) because it is no turn's answer: in the delivery ledger it would read
    as one, and the next boot would clear ``resume_pending`` of the turn the drain cut."""
    if getattr(event, "internal", False):
        return None
    for path in getattr(event, "_update_files", ()) if key != "drain_queued" else ():
        if (work := kept(runner).updates.get(path)) is not None:
            work.refused = True  # its file goes once the chat has the notice (``replied``)
    if key != "drain_queued" and event.get_command():  # its sender is told it does not run: no later start runs it
        note_inbound_settled(runner._delivery_adapter_for(event.source), event)
    return EphemeralReply(t(f"gateway.busy.{key}", action=runner._status_action_gerund()), ttl_seconds=0)


def _drop_update_files(runner: Any, event: Any) -> None:
    """The message is refused or stored elsewhere: the next process must not answer it from its update's file."""
    from gateway.fork_ext.restart_followups import acknowledge_followup
    for path in getattr(event, "_update_files", ()):
        if kept(runner).updates.pop(path, None) is not None:
            acknowledge_followup(path)


SETTLE_POLL_S = 0.25
# A message whose turn ended before the model saw it is handed over again this often by one process.
MAX_AGAIN = 2
# Why a stored message is in the spool: /stop holds it (it waits for /queue run), or /queue edit changed it.
HELD, EDITED = "queue_held", "queue_edited"
FOLLOWUPS_KEY = "restart_followups"  # display metadata of a user row: ids of the stored messages in it


@dataclass
class _InWork:
    """A stored message this process has handed over and not answered yet."""

    event: Any
    adapter: Any
    routes: set[str]
    taken: bool = False  # the adapter's intake has returned: until then an idle chat says nothing
    idle: bool = False  # its chat was idle at the last look
    refused: bool = False  # an update a drain refused; the notice may still be on its way
    replied: bool = False  # its sender got a reply that is no turn's answer, or the gateway refused it


@dataclass
class _Kept:
    """What one process keeps for ``gateway_restart_notification: false`` chats (``kept``)."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one spool write or load at a time, in arrival order
    queue_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one ``queue_mgmt`` change at a time; before ``lock``
    owed: bool = False  # something was kept in a drain and no replay has been started for it
    queued: set[str] = field(default_factory=set)  # spool files this process has already queued
    since: dict[str, float] = field(default_factory=dict)  # route -> time of its first message kept in this drain
    before: dict[str, int] = field(default_factory=dict)  # route -> older messages spooled after ``since``
    told: set[tuple] = field(default_factory=set)  # chats that got ``MISSED``
    arrived: list[tuple[str, Any, bool, asyncio.Future]] = field(default_factory=list)  # to store, see ``_store``
    writer: Optional[asyncio.Task] = None  # stores them
    last_ts: float = 0.0
    boot: str = field(default_factory=lambda: uuid.uuid4().hex[:8])  # names this process on the files it has in work
    in_work: dict[str, _InWork] = field(default_factory=dict)  # by spool file
    settling: Optional[asyncio.Task] = None  # deletes them
    updates: dict[str, Any] = field(default_factory=dict)  # by file: the open ``update_files.OpenUpdate``
    parked: dict[str, Any] = field(default_factory=dict)  # those left for the next process
    spooled_updates: set[str] = field(default_factory=set)  # ids of update files whose message is in the spool
    update_owners: weakref.WeakSet = field(default_factory=weakref.WeakSet)  # the ``update_files.UpdateFiles``
    sweeping: Optional[asyncio.Task] = None  # deletes the update files


MISSED = "I missed your message while restarting, please send it again"
NOT_RUN = "I did not run /{command} after the restart, please send it again"
DELETE_RETRY_S = 0.1  # the first wait before a failed delete is tried again; it doubles, up to a minute


def kept(runner: Any) -> _Kept:
    return runner.__dict__.setdefault("_kept_messages", _Kept())


def restart_notices_off(runner: Any, source: Any) -> bool:
    """True when the chat's platform sets ``gateway_restart_notification: false`` (a served profile's own
    entry first, as the shutdown notices read it): a planned restart says nothing there, replies included.
    What still speaks: the notice of a restart nobody planned, and the old reply to a message that could
    not be kept."""
    platform = getattr(source, "platform", None)
    if platform is None:
        return False
    profile_cfg = (getattr(runner, "_profile_configs", None) or {}).get(getattr(source, "profile", None))
    platform_cfg = profile_cfg.platforms.get(platform) if profile_cfg is not None else None
    if platform_cfg is None:
        return not runner._restart_notification_allowed(platform)
    return not platform_cfg.gateway_restart_notification


def stays_until_answered(runner: Any, event: Any) -> bool:
    """The stored message keeps its file until it is answered. Otherwise the file goes when the adapter has the
    message, and it is in memory only: not one that ``gateway.update_files`` had on disk before it was stored, nor
    one a person edited or held in the queue, which the platform would give again as first typed."""
    return bool(getattr(event, "_spooled_updates", ()) or getattr(event, "_queue_saved", None)
                or restart_notices_off(runner, event.source))


def update_ids(event: Any) -> tuple[str, ...]:
    """Ids of the update files whose messages *event* holds, also of those gone since it was stored."""
    return tuple(dict.fromkeys((*getattr(event, "_spooled_updates", ()),
                                *(followup_id(p) for p in getattr(event, "_update_files", ())))))


def _may_answer_a_prompt(route: str) -> bool:
    """An approval or a clarify waits in this chat, so its next message may be the answer. The next process
    could only hand that to the model as a bare "yes": it is never kept."""
    from approval.clarify_gateway import has_pending
    from approval.gate import has_blocking_approval
    return has_blocking_approval(route) or has_pending(route)


def _runs_a_shell_command(runner: Any, event: Any) -> bool:
    """A ``type: exec`` quick command, by its name or an alias. Its sender wants it now: it is never kept to run
    minutes later in another process."""
    command = event.get_command()
    for _hop in range(5 if command else 0):
        command, quick = runner._hm_quick_command(command)
        if quick is None or quick.get("type") != "alias":
            return quick is not None and quick.get("type") == "exec"
        command = (str(quick.get("target") or "").strip().lstrip("/").split() or [None])[0]
    return False


def _never_kept(runner: Any, event: Any, route: str) -> bool:
    if _may_answer_a_prompt(route):
        return True
    if not _runs_a_shell_command(runner, event):
        return False
    logger.warning("PHASE=restart_command_not_kept session=%s: a shell quick command is not run after the restart", route)
    return True


def question_stays_open(runner: Any, source: Any) -> bool:
    """Typed text that fits no choice of an open question normally withdraws it and becomes the next turn. In a
    drain there is none: with restart notices off it is refused, and the question keeps waiting for its answer."""
    return bool(runner._draining) and restart_notices_off(runner, source)


def queues_in_drain(runner: Any, event: Any, route: str, mode: str) -> bool:
    """``_queue_during_drain_enabled``, except that what is never kept (above) is refused, not queued as text."""
    if not runner._queue_during_drain_enabled(mode):
        return False
    return (getattr(event, "internal", False) or not restart_notices_off(runner, event.source)
            or not _never_kept(runner, event, route))


def _store(runner: Any, route: str, event: Any, *, admitted: bool) -> asyncio.Future:
    """Store *event* without a word to its sender; the future says whether that was done. Whatever arrives
    while one write runs is stored by the next one in a single pass: a process killed in the start or the drain
    must not leave a backlog waiting its turn in memory. ``admitted``: its sender was checked already."""
    state, stored = kept(runner), asyncio.get_running_loop().create_future()
    state.arrived.append((route, event, admitted, stored))
    if state.writer is None or state.writer.done():
        state.writer = runner._retain_background_task(asyncio.create_task(_store_arrived(runner)))
    return stored


async def _store_arrived(runner: Any) -> None:
    from gateway.fork_ext import restart_followups
    state = kept(runner)
    while state.arrived:
        async with state.lock:
            batch, state.arrived = state.arrived, []
            paths: list = []
            calls: list = []
            try:
                welcome = await _admitted(runner, batch)
                for _route, event, _admitted_before, _stored in batch:
                    await note_joined(runner._delivery_adapter_for(event.source), event)
                calls = [runner._followup_to_spool(route, event, None, kept=True) if id(event) in welcome else None
                         for route, event, admitted, _stored in batch]
                paths = await asyncio.to_thread(restart_followups.spool_batch, [c for c in calls if c is not None])
            except Exception:  # health: allow BLE001 -- whatever failed, the senders get the usual reply
                logger.warning("restart follow-up store failed", exc_info=True)
            finally:
                found = iter(paths)
                for (route, event, admitted, stored), call in zip(batch, calls or [None] * len(batch)):
                    path = next(found, None) if call is not None else None
                    done = call is not None and runner._followup_spooled(route, event, call, path)
                    if done and not admitted:
                        state.queued.add(str(path))  # it waits in this process's startup queue as well
                    if not stored.done():
                        stored.set_result(done)


async def _admitted(runner: Any, batch: list) -> set[int]:
    """The events of *batch* whose sender this gateway answers. The rest is never stored."""
    ok = {id(event) for _route, event, admitted, _stored in batch if admitted}
    homes: dict[Any, list] = {}
    for _route, event, admitted, _stored in batch:
        if not admitted:
            homes.setdefault(runner._authorization_home_for_source(event.source), []).append(event)
    for events in homes.values():  # one preparation per profile, not one per message
        ok.update(await runner._authorize_source_prepared(events[0].source, lambda events=events: [
            id(e) for e in events if runner._is_user_authorized_for_source(e.source)]) or ())
    return ok


def keeps_card_wake(runner: Any, event: Any) -> bool:
    """A card wake for a chat on the in-process queue: a drain stores it whatever began the drain, a SIGTERM too, and
    in every busy mode (t_9488ed0e). Not when the caller queues it in this drain."""
    from gateway.dead_home_wake import wake_cards
    from gateway.run_busy import chat_queue_in_process
    from gateway.wake_kind import KANBAN
    return (getattr(event, "internal", False) and chat_queue_in_process(runner, event.source)
            and bool(getattr(event, "wake_kind", None) == KANBAN or wake_cards(event))
            and not runner._queue_during_drain_enabled(runner._effective_busy_input_mode(event.source)))


async def store_card_wake(runner: Any, event: Any, route: str) -> bool:
    """Store a card wake (``keeps_card_wake``) to replay after what its chat had queued before the drain: the stop
    writes that queue later (``spool_time``), and replayed last an older wake of a card replaces the newer one."""
    state = kept(runner)
    event._hermes_sent_in_drain = True
    state.since.setdefault(route, time.time())  # before the write: the stop may store the queue meanwhile
    state.owed = True  # a drain that is called off must clear ``since``
    event._gateway_accepted = await runner._preserve_followup_across_restart(route, event, None)
    replay_carried(runner)
    return event._gateway_accepted


async def carry_silently(runner: Any, event: Any, route: str) -> bool:
    """With restart notices off, keep a person's message for the next process instead of answering it with a
    drain notice. False when the caller must answer as usual: notices on, an internal turn, what is never kept
    (above), or a message that could not be stored (silence would then lose it). A card wake is kept too
    (``keeps_card_wake``); its producer is told it was taken, so it does not send it again."""
    from gateway.session_ingress import executing_admission
    if keeps_card_wake(runner, event):
        return await store_card_wake(runner, event, route)
    if getattr(event, "internal", False) or not restart_notices_off(runner, event.source):
        return False
    if executing_admission.get():
        # Its FIFO row settles with this reply, and the replay would be refused as already admitted.
        return False
    if _never_kept(runner, event, route):
        return False
    state, began = kept(runner), time.time()
    if not await _store(runner, route, event, admitted=True):
        return False
    state.owed = True
    if getattr(event, "_hermes_kept_ts", None) is None:
        state.since.setdefault(route, began)
    replay_carried(runner)  # the restart may have been called off during the write
    return True


def _place(source: Any) -> tuple:
    return source.platform, source.profile, source.chat_id, source.thread_id


def park_during_start(runner: Any, event: Any) -> None:
    """Queue inbound until the start is done. It waits in memory: with restart notices off it is stored too, so
    that the next process answers it if this one dies first, and only then is nobody told that it waits.
    Not awaited: the chat would count as busy meanwhile, and its next message would get a busy reply.
    One that was still on its way here when a later one of its chat was parked goes in front of that one. What an
    earlier process left is not parked here, and stays in front."""
    runner._queue_startup_restore_event(event)
    event._hermes_parked = True
    queue, place = runner._startup_restore_queue, _place(event.source)
    parked = [(n, e) for n, e in enumerate(queue) if getattr(e, "_hermes_parked", False) is True and _place(e.source) == place]
    at, after = next(((n, e) for n, e in parked if e._received_at > event._received_at), (0, None))
    if after is not None:
        queue.insert(at, queue.pop())
    if not restart_notices_off(runner, event.source):
        return
    route, state = runner._session_key_for_source(event.source), kept(runner)
    event._hermes_kept_ts = state.last_ts = max(time.time(), state.last_ts + 2e-6)  # its place in the replay
    if after is not None:
        before = max((e._hermes_kept_ts for n, e in parked if n < at), default=after._hermes_kept_ts - 2e-6)
        event._hermes_kept_ts = (before + after._hermes_kept_ts) / 2
    event._hermes_storing = runner._retain_background_task(asyncio.create_task(_store_or_tell(
        runner, event, None if _never_kept(runner, event, route) else _store(runner, route, event, admitted=False))))


def parked_with_those_before(runner: Any, event: Any, session_key: str) -> bool:
    """Park *event*, which found its chat busy, when no turn runs there: the chat is busy only while its message
    before this one is parked. In the adapter's slot a second command replaced the first, and a message queued behind a
    command waited until the chat's next turn: parking a command starts none. Who sent it is checked when it is stored
    and when it is replayed, as for a message that finds the chat idle: to wait for that here would let a later one
    overtake it."""
    if (not getattr(runner, "_startup_restore_in_progress", False) or event.internal
            or getattr(event, "_hermes_startup_restore_replay", False) or runner._is_session_running(session_key)):
        return False
    park_during_start(runner, event)
    event._gateway_accepted = True
    return True


async def _store_or_tell(runner: Any, event: Any, stored: Optional[asyncio.Future]) -> None:
    if stored is not None and await stored:
        event._hermes_restart_followup_path = event._followup_files[0]
        return
    if await runner._authorize_source_prepared(event.source):  # a stranger is refused once the queue drains
        runner._maybe_ack_startup_restore_queue(event.source)


def spool_time(runner: Any, route: Optional[str], event: Any, keep: bool) -> float:
    """The time a spooled message sorts by at the replay: when it was sent, not when it was written. A drain
    writes what a chat had queued BEFORE it only at the stop, after the messages kept meanwhile."""
    now, state = time.time(), kept(runner)
    if keep:
        event._hermes_sent_in_drain = True
    if keep or getattr(event, "_followup_files", ()):  # a replay the next drain caught keeps its place
        return getattr(event, "_hermes_kept_ts", None) or now
    since = state.since.get(route or "")
    if since is None or getattr(event, "_hermes_sent_in_drain", False):
        return now
    older = state.before[route or ""] = state.before.get(route or "", 0) + 1
    return since - 0.002 + min(older, 900) * 2e-6


def followup_id(path: Any) -> str:
    """The id of a stored message: the part of its file name that no rename changes."""
    return Path(path).name.split(".")[0]


def followup_metadata(event: Any) -> dict[str, list[str]]:
    """For the transcript row of the turn *event* opens: which stored messages it holds. A wake has no platform
    id and a joined message only its head's, so the row says it itself (``_own_rows``)."""
    files = (*getattr(event, "_followup_files", ()), *getattr(event, "_update_files", ()))
    return {FOLLOWUPS_KEY: [followup_id(p) for p in files]} if files else {}


async def load_kept(runner: Any, *, called_off: bool = False) -> tuple[list[dict], int]:
    """``take_followups`` without the files this process has already queued, nor those a dead process had in
    work and did answer. A person's stale message on a platform with restart notices off comes back too, marked
    ``_missed``; so does one of a profile whose own setting is not loaded yet (``drop_unwanted_notices``).
    ``called_off``: no new process, so where notices are on a file waits for the next boot, untouched."""
    from gateway.fork_ext.restart_followups import acknowledge_followup, restored_admission, take_followups
    from gateway.goal_wake_replay import one_checkin_per_chat
    from gateway.session import SessionSource

    def missed(record: dict) -> bool:
        if (record.get("event") or {}).get("internal") or restored_admission(record).get("is_bot"):
            return False
        if record.get("updates"):
            return True
        source = SessionSource.from_dict(record["source"])
        served_later = (getattr(runner.config, "multiplex_profiles", False) and source.profile
                        and source.profile not in (getattr(runner, "_profile_configs", None) or {}))
        return bool(served_later) or restart_notices_off(runner, source)

    def _load() -> tuple[list[dict], int]:
        records, stale = take_followups(missed=missed, skip=frozenset(state.queued), only=(
            lambda r: restart_notices_off(runner, SessionSource.from_dict(r["source"]))) if called_off else None)
        state.spooled_updates.update(i for r in records for i in r.get("updates") or ())
        # Stored a second time by a process killed before it deleted the first file (``stored_again``).
        twice = {i for r in records for i in r.get("replaces") or ()}
        done = [r for r in records if followup_id(r["_spool_path"]) in twice]
        records = [r for r in records if not any(r is d for d in done)]
        for record in done:
            acknowledge_followup(record["_spool_path"])
        # One of /queue can have been answered before it was marked as in work: its turn began while it was written.
        again = [r for r in records if r.get("_offered") or r.get("reason") in (HELD, EDITED)]
        done = [r for r in again if _taken_up(runner, r["session_key"], followup_id(r["_spool_path"]),
                                               _own_message_id(r.get("event")) if r.get("_offered") else None)]
        again = [r for r in again if r.get("_offered") or any(r is d for d in done)]
        for record in done:
            acknowledge_followup(record["_spool_path"])
        if again:
            logger.warning("PHASE=restart_followups_offered_again count=%d already_answered=%d: a process that died "
                           "had them in work", len(again) - len(done), len(done))
        return one_checkin_per_chat(runner, [r for r in records if not any(r is d for d in done)]), stale

    state = kept(runner)
    async with state.lock:
        records, stale = await asyncio.to_thread(_load)
        state.queued.update(r["_spool_path"] for r in records)
        state.since.clear()
        state.before.clear()
    return records, stale


def mark_loaded(event: Any, record: dict) -> None:
    event._hermes_restart_followup_path = record["_spool_path"]
    event._followup_files = (record["_spool_path"],)
    if record.get("reason") in (HELD, EDITED) and not record.get("_missed"):
        # One in work was released: the next /stop must store it as held again.
        event._queue_saved = (EDITED if record.get("_offered") else record["reason"], record["text"], record.get("ts"))
    event._spooled_updates = tuple(record.get("updates") or ())
    event._hermes_kept_ts = record.get("ts")
    if record.get("_offered"):
        event._maybe_answered = True
    if record.get("_missed"):
        event._hermes_missed = True
        event.internal = True  # nobody waits for a turn on it: it must not hold back the chat's own resume


def note_has(runner: Any, event: Any) -> None:
    """The gateway has every message *event* stands for: no sweep gives one again, unless the replay is refused."""
    from session_rules.fork_markers import steer_origin_ids
    event.source._restart_followup_message_ids = (  # an unread steer has no id of its own
        event.message_id, *getattr(event, "merged_message_ids", ()), *steer_origin_ids(event.text))
    for mid in event.source._restart_followup_message_ids:
        runner._note_held_platform_message(event.source, mid)


async def restore_held(runner: Any, record: dict, event: Any) -> bool:
    """A /queue item that /stop held when its process ended goes back into the held store, never replayed as a turn
    (spec 2026-10-12 D22/I13). One the dead process had released (in work) is no longer held: it runs. A person's
    keeps its file: the next kill may come before anything else stores it."""
    from gateway import queue_mgmt
    from gateway.fork_ext.restart_followups import acknowledge_followup
    if record.get("reason") != HELD or record.get("_offered"):
        return False
    runner._session_state(record["session_key"]).conversation.held_queue.append(event)
    queue_mgmt.log_items(runner, "restart_restore", record["session_key"], [event], with_preview=False)
    note_has(runner, event)
    if not queue_mgmt.is_person_item(runner, event):
        event._followup_files = ()
        await asyncio.to_thread(acknowledge_followup, record["_spool_path"])
    return True


async def drop_unwanted_notices(runner: Any, queue: list) -> None:
    """The start is over and every served profile has its settings: a missed message whose profile has restart
    notices on is set aside without a word, as in a gateway of its own. Not one of ``gateway.update_files``: its
    sender was told nothing, or that it is queued."""
    from gateway.fork_ext.restart_followups import set_aside
    for event in [e for e in queue if getattr(e, "_hermes_missed", False) and not stays_until_answered(runner, e)]:
        queue[:] = [e for e in queue if e is not event]
        await asyncio.to_thread(set_aside, event._followup_files[0], ".stale")


async def _delete_before_it_runs(runner: Any, adapter: Any, event: Any, path: str) -> bool:
    """False when a command's file is still there. The command is then dropped, not held: run later, a stored /undo
    would take back a newer turn."""
    try:
        await asyncio.to_thread(Path(path).unlink, missing_ok=True)
    except OSError:
        logger.warning("PHASE=restart_command_dropped: /%s is not run, its file %s cannot be deleted",
                       event.get_command(), path, exc_info=True)
        runner._retain_background_task(asyncio.create_task(_drop_command(runner, adapter, event, path)))
        return False
    return True


async def _drop_command(runner: Any, adapter: Any, event: Any, path: str) -> None:
    """Tell the chat, then try the delete until it works, or the next start would replay the command. ``queued`` has
    the file until then: no load of this process takes it up again."""
    source = event.source
    note_inbound_settled(adapter, event)
    try:
        result = await adapter._send_with_retry(
            chat_id=source.chat_id, content=NOT_RUN.format(command=event.get_command()),
            metadata={**(runner._thread_metadata_for_source(source) or {}), "_interim_send": True})
        error = None if result.success else (result.error or "refused")
    except Exception as exc:  # health: allow BLE001 -- any adapter's send failure means the same: not told
        error = type(exc).__name__
    if error is not None:
        logger.warning("The notice of a command that was not run could not be delivered (%s)", error)
    delay = DELETE_RETRY_S
    while True:
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60.0)
        try:
            await asyncio.to_thread(Path(path).unlink, missing_ok=True)
        except OSError:
            continue
        kept(runner).queued.discard(path)
        return


async def hand_over(runner: Any, adapter: Any, event: Any) -> None:
    """The startup queue's next event: a message becomes a turn, a missed one its notice. A stored message's
    file stays, marked as in work, until the message is answered (``_settle``). A command's file goes before it
    runs: a second /undo or /yolo does harm, so a command is run at most once."""
    if (storing := getattr(event, "_hermes_storing", None)) is not None:
        await asyncio.wait({storing})  # its file must be known, or it would be left behind and answered again
    if not stays_until_answered(runner, event):
        if event.get_command() and (path := getattr(event, "_hermes_restart_followup_path", None)):
            gone = await _delete_before_it_runs(runner, adapter, event, path)
            event._hermes_restart_followup_path = None  # the caller has nothing left to delete
            if not gone:
                return
        event._followup_files = ()  # the caller deletes the file once the adapter has the message
        return await adapter.handle_message(event)
    if getattr(event, "_hermes_missed", False):
        return await tell_missed(runner, adapter, event)
    state = kept(runner)
    if event.get_command():
        for path in event._followup_files:
            if not await _delete_before_it_runs(runner, adapter, event, path):
                return
        state.queued.difference_update(event._followup_files)
        event._followup_files = ()
    elif event._followup_files and runner._external_drain_active and not event.internal:
        # An operator's drain refuses new turns: the message waits on disk until it lifts (``replay_carried``).
        state.queued.difference_update(event._followup_files)
        state.owed = True
        return replay_carried(runner)
    await _put_in_work(runner, adapter, event)
    await adapter.handle_message(event)
    for work in [w for w in state.in_work.values() if w.event is event]:
        # The intake can move an event to another topic of its chat.
        work.routes.add(runner._session_key_for_source(event.source))
        work.taken = True


def replay_busy_mode(event: Any, mode: str) -> str:
    """A replayed message queues behind the one before it, in every busy mode: nobody means it to interrupt or
    steer that one now, and in a turn of its own the transcript shows that the model got it."""
    from_the_start = getattr(event, "_hermes_startup_restore_replay", False) and getattr(event, "_update_files", ())
    return "queue" if getattr(event, "_followup_files", ()) or from_the_start else mode


async def _put_in_work(runner: Any, adapter: Any, event: Any) -> None:
    from gateway.fork_ext.restart_followups import mark_in_work
    state, files = kept(runner), []
    async with state.lock:  # a load in between would find the new name, know it from nowhere and queue it again
        for path in getattr(event, "_followup_files", ()):
            try:
                marked = await asyncio.to_thread(mark_in_work, path, state.boot)
            except OSError:
                logger.warning("restart follow-up %s could not be marked as in work", path, exc_info=True)
                marked = path
            state.queued.discard(path)
            state.queued.add(marked)
            state.in_work[marked] = _InWork(event, adapter, {runner._session_key_for_source(event.source)})
            files.append(marked)
    event._followup_files = tuple(files)
    if files and (state.settling is None or state.settling.done()):
        state.settling = runner._retain_background_task(asyncio.create_task(_settle(runner)))


async def waits_in_queue(runner: Any, route: str, event: Any) -> None:
    """*event* waits in its chat's queue and is on disk: its file goes once it is answered."""
    await _put_in_work(runner, runner._delivery_adapter_for(event.source), event)
    for work in [w for w in kept(runner).in_work.values() if w.event is event]:
        work.routes.add(route)
        work.taken = True


async def _forget(state: _Kept, path: str) -> None:
    from gateway.fork_ext.restart_followups import acknowledge_followup
    if state.in_work.pop(path, None) is not None:
        await asyncio.to_thread(acknowledge_followup, path)
        state.queued.discard(path)


def nobody_was_told(runner: Any, event: Any) -> None:
    """The turn on *event* failed and so did its error notice: an idle chat is no answer. Its files stay for the
    next process, not for this one, which would try in a loop."""
    for path in getattr(event, "_followup_files", ()) if runner is not None else ():
        if kept(runner).in_work.pop(path, None) is not None:
            logger.warning("PHASE=restart_followup_unanswered: the turn failed and its sender could not be told; "
                           "the message is offered again after the next start")
    from gateway.update_files import _park
    for path in getattr(event, "_update_files", ()) if runner is not None else ():
        _park(kept(runner), path)


def replied(runner: Any, event: Any) -> None:
    """The sender of *event* got a reply, or the gateway refused the message: no transcript row is owed."""
    files = (*getattr(event, "_followup_files", ()), *getattr(event, "_update_files", ())) if runner is not None else ()
    for path in files:
        if (work := kept(runner).in_work.get(path) or kept(runner).updates.get(path)) is not None:
            work.replied = True
            if work.refused:  # not before: a process killed while the notice is sent would leave no trace of it
                _drop_update_files(runner, event)


def chat_cleared(runner: Any, route: str) -> None:
    """A /stop or /new in the chat: what it was working on or had waiting must not start by itself again."""
    for work in (*kept(runner).in_work.values(), *kept(runner).updates.values()):
        work.replied = work.replied or route in work.routes


async def _settle(runner: Any) -> None:
    """Once its chat is idle, delete the file of each message in work that the model began to answer (its row alone is
    written before the first model call) or whose sender got a reply. Any other was cut: it is handed over again. Until then a
    killed process leaves the file, and the next one asks the transcript (``load_kept``)."""
    state = kept(runner)
    while state.in_work:
        await asyncio.sleep(SETTLE_POLL_S)
        for path, work in list(state.in_work.items()):
            was_idle, work.idle = work.idle, work.taken and not _chat_busy(runner, work)
            if not (was_idle and work.idle):  # twice: a turn may be between two of its owners
                continue
            if runner._draining and await asyncio.to_thread(_cut_before_an_answer, runner, path, work):
                continue  # the next process offers it again
            if work.replied or runner._mute_drops(work.event) or await asyncio.to_thread(_model_got, runner, path, work):
                await _forget(state, path)
            elif not runner._draining and state.in_work.pop(path, None) is not None:
                _again(runner, path, work.event)


def _again(runner: Any, path: str, event: Any) -> None:
    """Its turn ended, or its place in the queue went, before the model saw the message."""
    if any(path in getattr(e, "_followup_files", ()) for e in runner._startup_restore_queue):
        return  # joined into one that is handed over again already
    times = event._cut_times = getattr(event, "_cut_times", 0) + 1
    again = times <= MAX_AGAIN
    logger.warning("PHASE=restart_followup_cut times=%d: the model never saw the message; it is handed over again %s",
                   times, "now" if again else "after the next start")
    if again:
        runner._queue_startup_restore_event(event)
        runner._schedule_startup_restore_queue_drain()


def _chat_busy(runner: Any, work: _InWork) -> bool:
    """A turn runs or a message waits in one of the chat's lanes. What /stop holds does not count: it is stored
    by the stop, and must not run by itself."""
    for route in work.routes:
        if (runner._is_session_running(route) or runner._overflow_queue(route)
                or runner._holds_unreleased_turn_lease(route)):
            return True
        for adapter in (work.adapter, runner._adapter_for_source(work.event.source)):
            if any(route in (getattr(adapter, lane, None) or ())
                   for lane in ("_active_sessions", "_pending_messages", "_text_debounce")):
                return True
            task = (getattr(adapter, "_session_tasks", None) or {}).get(route)
            if task is not None and not task.done():
                return True
    return False


def _own_rows(runner: Any, route: str, own_id: str, message_id: Any) -> tuple[Optional[list], int]:
    """``(rows, index of the row that holds the stored message)``. -1: it is in the transcript without a row of
    its own (steered into a turn, or compacted since). ``(None, 0)``: it is not there, or nobody can tell."""
    entry = runner.session_store.lookup_by_session_key(route)
    if entry is None:
        return None, 0
    try:
        rows = runner.session_store.load_transcript_rows(entry.session_id)
    except Exception:  # health: allow BLE001 -- unreadable: offered again, marked as maybe answered
        logger.warning("transcript of %s not readable for a restart follow-up", route, exc_info=True)
        return None, 0
    own = [i for i, row in enumerate(rows) if own_id in ((row.get("display_metadata") or {}).get(FOLLOWUPS_KEY) or ())
           or (message_id and str(row.get("message_id")) == str(message_id))]
    if own:
        return rows, own[-1]
    present = bool(message_id) and runner.session_store.has_platform_message_id_answerable(
        entry.session_id, str(message_id)) == (True, True)
    return (rows, -1) if present else (None, 0)


def _own_message_id(message: Any) -> Any:
    """The message id by which a transcript row answers for all of *message*, an event or the fields a file holds
    of one. None for a joined one, which has the id of only one of its messages, and for an edit, which has that
    of the message it changes: there only a row that names the file (``followup_metadata``) tells."""
    merged, edited, message_id = (
        message.get(name) if isinstance(message, dict) else getattr(message, name, None)
        for name in ("inbound_merged", "edit_revision", "message_id"))
    return None if merged or edited else message_id


def _taken_up(runner: Any, route: str, own_id: str, message_id: Any) -> bool:
    """The message is in its chat's transcript and the model began to answer it: it was answered, or a restart
    resumes the turn. A turn cut before that is not resumed when anything else waits in the chat."""
    from agent.turn_failure_copy import FAILED_TURN_WIRE_MARKER
    rows, own = _own_rows(runner, route, own_id, message_id)
    return rows is not None and (own < 0 or any(
        row.get("role") == "assistant" and row.get("content") != FAILED_TURN_WIRE_MARKER for row in rows[own:]))


def _model_got(runner: Any, path: str, work: _InWork) -> bool:
    message_id = _own_message_id(work.event)
    return any(_taken_up(runner, r, followup_id(path), message_id) for r in work.routes)


def _cut_before_an_answer(runner: Any, path: str, work: _InWork) -> bool:
    """The restart cut the chat's turn before the model began to answer this message."""
    marked = any(getattr(runner.session_store.lookup_by_session_key(r), "resume_pending", False) is True
                 for r in work.routes)
    return marked and not _model_got(runner, path, work)


def stored_again(runner: Any, event: Any, path: Any, call: Optional[dict[str, Any]] = None) -> None:
    """*event* is on disk as *path* now: the files it came from are done. With *call*, what was written: only those it
    holds. One of a message that joined *event* during the write (a photo) stays, nothing else has that message."""
    from gateway.fork_ext.restart_followups import acknowledge_followup
    if event is None:
        return
    files, updates = getattr(event, "_followup_files", ()), getattr(event, "_update_files", ())
    written = {*map(followup_id, call["replaces"]), *call["updates"]} if call else {*map(followup_id, (*files, *updates))}
    joined, joined_updates = (tuple(p for p in those if followup_id(p) not in written) for those in (files, updates))
    event._update_files = tuple(p for p in updates if p not in joined_updates)
    state, event._spooled_updates = kept(runner), update_ids(event)
    for old in (p for p in files if p not in joined):
        state.in_work.pop(old, None)
        state.queued.discard(old)
        acknowledge_followup(old)
    _drop_update_files(runner, event)
    event._followup_files, event._update_files = (str(path), *joined), joined_updates


async def tell_missed(runner: Any, adapter: Any, event: Any) -> None:
    """Tell the chat, once, that its message was too old to answer. The file is set aside only after that:
    a send that fails is tried again at the next boot."""
    from gateway.fork_ext.restart_followups import set_aside
    from gateway.session_identity import transport_profile_of
    source, state = event.source, kept(runner)
    path = event._followup_files[0]
    chat = (source.platform, getattr(source, "profile", None), transport_profile_of(source),
            str(source.chat_id), getattr(source, "thread_id", None))
    if chat not in state.told:
        try:
            result = await adapter._send_with_retry(
                chat_id=source.chat_id, content=MISSED,
                metadata={**(runner._thread_metadata_for_source(source) or {}), "_interim_send": True})  # ends no live stream
            error = None if result.success else (result.error or "refused")
        except Exception as exc:  # health: allow BLE001 -- any adapter's send failure means the same: not told
            error = type(exc).__name__
        if error is not None:
            logger.warning("Missed-message notice not delivered (%s); it is tried again at the next boot", error)
            return
        state.told.add(chat)
    await asyncio.to_thread(set_aside, path, ".stale")


def replay_carried(runner: Any) -> None:
    """Answer what ``carry_silently`` kept, as soon as this process accepts work again: nobody was told to
    wait, and the next boot may be days away. Called wherever a block ends; a no-op while another one holds."""
    state = kept(runner)
    if not state.owed or runner._draining or runner._external_drain_active or runner._stop_task is not None:
        return
    state.owed = False

    async def _replay() -> None:
        await runner._load_restart_followups(called_off=True)
        if not runner._startup_restore_in_progress:  # else the start's own release of the queue answers it
            runner._schedule_startup_restore_queue_drain()

    runner._retain_background_task(asyncio.create_task(_replay()))
