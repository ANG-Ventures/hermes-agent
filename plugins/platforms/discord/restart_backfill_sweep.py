"""The reconnect sweep: read what was typed while this gateway was not listening and run each message once.

Three sources, in this order:

1. Chats with an entry (``restart_backfill_seen``): every span this gateway neither heard live nor read (between
   two stretches of listening, and from the newest message heard to the present), page after page, however many
   messages that is; and each message an earlier process heard there and did not finish, by its id, when it was
   typed less than ``UNFINISHED_WITHIN_S`` ago. Each message read is recorded as read at once, so a read that fails or is cut goes on
   where it stopped and never goes back over a message heard live.
2. Chats with no entry, so first used while the gateway was away: guild channels and threads whose newest
   message is after the gap began (from the client's cache, no request), and the DM of every allowlisted user
   id. Discord gives a bot no list of its DM channels, so a first DM from a person allowed only by role or by
   ``*`` cannot be found.
3. Channels of the older active-channel map that have no entry yet (the first start after an upgrade): the
   earlier window (look-back, per-channel limit, channel cap), once.

A message older than ``RUN_WITHIN_S`` is not run, whatever it says: a gateway switched off for a week does not carry
out a week of requests at its start. No read that runs messages starts before that bound; what was left out is counted
for the summary line.

Not found, by design: a message in a thread that somebody closed by hand while the gateway was away for less than an
hour. The thread is not in the cache, and a request for every known chat missing there is only made after a longer
absence (``_ARCHIVE_AFTER_S``).

A message this gateway heard live is never read back, by age or by position. One it finished without a transcript
row (a command, a typed answer to a question, a typed approval, one a gate refused, one dropped by ``/new``,
``/queue clear``, ``/mute`` or the emergency stop) is not run by a later start; one it had not finished is, inside
``UNFINISHED_WITHIN_S``: a message counts as finished only when the transcript holds it or the gateway said it
consumed, refused or dropped it, not when it was parked, queued or handed to a turn. One whose chat a breaker
suspended mid-turn is finished only once the chat is owed the notice that it was not answered. Within one process a
message it heard or ran is not given again.

A command, heard live or typed while away, is unfinished until it begins (``note_command_starts``): parked while the
gateway starts or queued behind a turn when the process died, it is run by the next start. That it is about to begin
is on disk first, and that it began is one short append right before it acts, so it never runs twice: a kill before
the append leaves it to the next start, and after one behind it, until the command is over, the next start tells the
chat once that it may not have run (``_tell_cut_commands``). One a sweep gives is not run when the state cannot be written (the folder is
not writable), neither here nor when it begins (``command_starts``).

Cost at start, one request in flight at a time through discord.py's rate limiter: a guild chat costs a request
(one per 100 messages to read) only when it has a message newer than the last one heard there, a span left
unread by an earlier start, or a message heard in the last ``UNFINISHED_WITHIN_S`` (Discord can skip an event, and
only a read shows it); a known DM costs two (open the channel, read it); each message heard and not finished
costs one, unless the transcript has it by then; an allowlisted user with no known DM costs two, once; and when nothing was heard for an hour, each known
guild chat that is not in the cache (an archived thread) costs one to look at; and when nothing was heard for
``RUN_WITHIN_S``, each chat read costs one more, to count what is left out. The transcript stays the authority on
what already ran (INV-1).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from gateway.platforms.helpers import in_durable_queue
from plugins.platforms.discord.restart_backfill_seen import epoch_of, snowflake_at
from plugins.platforms.discord.restart_backfill_window import already_taken, read_missed_window

logger = logging.getLogger(__name__)

_SETTLED, _UNANSWERABLE = "settled", "unanswerable"
# Discord's shortest thread auto-archive. A thread written to while the gateway was away for less than this is
# still active, so in the cache; past it the thread can be archived again with the message unread.
_ARCHIVE_AFTER_S = 3600.0
# A message older than this when the sweep reads it is not run. It also keeps every read inside what the holder
# remembers of the messages it took (7 days, ``fabric.connector.buffer.KEEP_S``).
RUN_WITHIN_S = 86400.0
# A message an earlier process heard and did not finish is run only this long after it was typed; past it, it is
# settled. The gateway before this record re-read 15 minutes, so no path that leaves a handled message unfinished
# can bring it back later than that gateway did. Given up: a message that waited longer behind a turn, or whose
# gateway stayed down longer, when the process died.
UNFINISHED_WITHIN_S = 900.0
CUT_COMMAND = "⚠️ The gateway stopped as /{command} began, so it may not have run. Send it again if it did not."


@dataclass
class _After:
    """What ``channel.history(after=)`` reads: an ``id``."""

    id: int


@dataclass
class _Sweep:
    adapter: Any
    generation: int = 0
    floor: int = 0
    oldest: int = 0  # no message up to this id is run (``RUN_WITHIN_S``)
    stale: int = 0   # no unfinished message up to this id is run (``UNFINISHED_WITHIN_S``)
    after: int = 0   # where the span being read began; 0 outside one
    long_away: bool = True
    channels: int = 0
    reinject_attempts: int = 0
    skipped_in_transcript: int = 0
    skipped_held: int = 0
    reinject_failed: int = 0
    unanswerable_channels: int = 0
    unread_channels: int = 0
    left_out: int = 0
    given_up: int = 0

    @property
    def state(self) -> Any:
        return self.adapter._restart_recovery

    @property
    def recovered(self) -> bool:
        return not (self.reinject_failed or self.unanswerable_channels or self.unread_channels)


async def _recover(sweep: _Sweep, msg: Any) -> str:
    """Re-inject ``msg`` through the normal inbound path unless a session already holds it."""
    adapter, state = sweep.adapter, sweep.state
    # Skip system / self / banner / other-bot (INV-2).
    own_id = getattr(getattr(adapter._client, "user", None), "id", None)
    if not adapter._history_message_is_conversational(msg) or getattr(getattr(msg, "author", None), "id", None) == own_id:
        state.settled([msg.id])
        return _SETTLED
    msg_id = str(getattr(msg, "id", ""))
    # Held by the gateway already (a restart follow-up replayed from the spool / a restored /queue item), or heard
    # or run by this process: not in the transcript yet, but not missed either. Recovering it would deliver it twice.
    if state.taken(msg_id) or adapter.platform_message_is_held(msg_id):
        sweep.skipped_held += 1
        return _SETTLED
    session_id = adapter._resolve_session_id_for_message(msg)
    # INV-9: recover ONLY on a positive "absent" answer.
    answered, present = already_taken(adapter, session_id, msg_id)
    if not answered:
        return _UNANSWERABLE
    if present or int(msg.id) <= sweep.oldest:
        sweep.skipped_in_transcript += present
        sweep.left_out += not present
        state.settled([msg.id])
        return _SETTLED
    if adapter._typed_command(msg):
        # No transcript will say it ran, and it may end this process (``/restart``): the gateway has it written down
        # as finished before it acts (``note_command_starts``). With a state that cannot be written it is not run.
        state.note_read(msg, sweep.after)
        if not await asyncio.to_thread(state.flush):
            sweep.reinject_failed += 1
            logger.warning("[%s] backfill: a command typed while away was not run: the restart-recovery state "
                           "could not be written", adapter.name)
            return _SETTLED
    elif state.take(msg.channel.id, msg.id):  # unfinished from here: a kill before its row has the next start run it
        if not await asyncio.to_thread(state.flush):
            logger.warning("[%s] backfill: the restart-recovery state could not be written; a kill soon after this can "
                           "lose a message that was queued with message %s", adapter.name, msg_id)
    # The FULL normal handler (INV-4): the same dedup / self / system / bot / allowlist / mention gates as a live
    # message. ``reinject_attempts`` counts attempts: a gate can refuse without raising.
    try:
        admitted = await adapter._dispatch_incoming_message(msg)
        sweep.reinject_attempts += 1
    except Exception:
        sweep.reinject_failed += 1
        if state.unfinished_of([msg.id]):  # not a command that had begun
            state.unfinished(msg.channel.id, msg.id)  # the next sweep finds it (INV-8)
        logger.debug("[%s] backfill: re-inject failed for msg %s", adapter.name, msg_id, exc_info=True)
        return _SETTLED
    if admitted is not True:
        state.settled([msg.id])
    return _SETTLED


def event_ids(state: Any, event: Any) -> list[Any]:
    """The id of every message ``event`` stands for. One stored over a restart names only its first; the others were
    written down when it was stored (``joined``)."""
    ids = [getattr(getattr(event, "raw_message", None), "id", None), getattr(event, "message_id", None),
           *(getattr(event, "_constituent_message_ids", None) or ()), *getattr(event, "merged_message_ids", ())]
    return ids + state.joined_into(ids)


async def split_from_restored(adapter: Any) -> None:
    """Before the sweep looks and before a turn's row can exist: ``SeenChatsState.split_from_restored``."""
    state = adapter._restart_recovery
    if state.split_from_restored(adapter.platform_message_is_held) and await asyncio.to_thread(state.flush):
        state.split_saved()


def turn_row_id(event: Any) -> Any:
    """The message id by which the transcript row of ``event``'s turn is found. A turn joined behind an unread steer has
    none of its own: the row names the steer's messages in its text, and the first of them stands for the turn."""
    message_id = getattr(event, "message_id", None)
    return message_id if message_id is not None else next(iter(getattr(event, "merged_message_ids", ())), None)


async def command_starts(adapter: Any, event: Any) -> bool:
    """A typed command is about to act and no transcript will say it ran: on disk first, so no later start runs it.
    Until this returns it is unfinished like any message, so one killed while it waited runs at the next start. That
    took two writes: with the slow one alone it counted as finished while it still waited for its turn on a busy loop
    (11 commands of a kill run were lost in those 45 to 200 ms). False when a
    sweep gave it and that write failed: the disk still says unfinished, so it would run now and again at the next
    start. It stays unfinished and does not run. One typed live runs all the same: a full disk never blocks /stop."""
    state, ids, swept, prepared = adapter._restart_recovery, [], {}, False
    try:
        ids = event_ids(state, event)
        swept = state.swept(ids)
        starting = state.unfinished_of(ids)
        if not starting:
            return True
        prepared = await asyncio.to_thread(state.command_about_to_start, starting)
        if prepared:
            state.command_begins(starting)
            _note_when_over(adapter, state, starting)
            return True
    except Exception:
        logger.debug("[%s] could not record a command", adapter.name, exc_info=True)
    if not swept:
        state.settled(ids)
        if prepared:  # the state can be written and the short append could not: the disk still says unfinished
            await asyncio.to_thread(state.flush)
        return True
    for mid, cid in swept.items():
        state.take(cid, mid)
    logger.warning("[%s] backfill: the command in message %s was not run: the restart-recovery state could not be "
                   "written", adapter.name, ", ".join(map(str, swept)))
    return False


def _note_when_over(adapter: Any, state: Any, ids: list[int]) -> None:
    """The command is over when the task that runs it ends: whatever path it took, its reply is out by then. One that a
    stop of the gateway cancelled is not."""
    def ended(task: asyncio.Task) -> None:
        if not (task.cancelled() and getattr(adapter.gateway_runner, "_draining", False) is True):
            state.command_over(ids)
    if (task := asyncio.current_task()) is not None:
        task.add_done_callback(ended)


async def _tell_cut_commands(sweep: _Sweep) -> None:
    """A command that had begun when the last process died is never run again (it could act twice), and it may not have
    acted: its chat is told once. That it is told is on disk before the send (7 of 39 were told twice in a kill run);
    a failed send is tried again by the next sweep."""
    adapter, state = sweep.adapter, sweep.state
    for mid, cid in sorted(state.untold().items()):
        try:
            if mid > sweep.oldest:
                channel = adapter._client.get_channel(int(cid)) or await adapter._client.fetch_channel(int(cid))
                found = [one async for one in channel.history(after=_After(mid - 1), oldest_first=True, limit=1)]
                command = adapter._typed_command(found[0]) if found and int(found[0].id) == mid else None
                if command and not getattr(found[0].author, "bot", False):
                    state.told(mid)
                    await asyncio.to_thread(state.flush)
                    sent = await adapter._send_with_retry(chat_id=cid, content=CUT_COMMAND.format(command=command))
                    if not sent.success:
                        raise RuntimeError(sent.error)
                    logger.warning("[%s] PHASE=cut_command_told msg_id=%s", adapter.name, mid)
        except Exception as exc:
            if not _gone(exc):
                logger.warning("[%s] backfill: the chat of the cut command %s is not told yet", adapter.name, mid, exc_info=True)
                state.told(mid, failed_in=cid)
                continue
        state.told(mid)


def _session_of(store: Any, source: Any) -> Optional[str]:
    store._ensure_loaded()
    entry = store._entries.get(store._generate_session_key(source))
    return entry.session_id if entry is not None else None


async def settle_turn(adapter: Any, event: Any) -> None:
    """A turn's handler returned for ``event``: its messages are finished once the transcript holds the turn's
    row. One that only waits (parked while the gateway starts, queued behind a turn) or whose turn left no row
    stays unfinished, and a later start that finds no row runs it. A message typed in the chat meanwhile and
    steered or redirected into the turn is finished once the turn's session holds it: its row names it only in
    its text, which no lookup finds after ``/new`` (6 of 6 answered again 16 minutes later)."""
    state, store, turn_id = adapter._restart_recovery, getattr(adapter, "_session_store", None), turn_row_id(event)
    if turn_id is None or store is None:
        return
    done = state.unfinished_of(event_ids(state, event))
    source, session_id = getattr(event, "source", None), None
    if done and getattr(event, "message_id", None) is None:  # a row that names it only in its text: its session is asked
        session_id = _session_of(store, source)
    if done and await asyncio.to_thread(already_taken, adapter, session_id, str(turn_id)) != (True, True):
        done = []
    joined = len(done) > 1  # no row names a message the turn was joined from: on disk at once
    others = [mid for mid in state.held_in([getattr(source, "chat_id", None), getattr(source, "thread_id", None)])
              if mid not in done]
    if others:
        session_id = _session_of(store, source)
        for mid in others if session_id else ():
            if await asyncio.to_thread(store.has_platform_message_id_answerable, session_id, str(mid)) == (True, True):
                done.append(mid)
                joined = True
    if state.settled(done) and joined:
        asyncio.get_running_loop().run_in_executor(None, state.flush)


async def _count_left_out(sweep: _Sweep, channel: Any, after: int, upto: int) -> None:
    """Count what was typed in ``channel`` after ``after`` and is too old to run: one request, so at most 100."""
    async for msg in channel.history(after=_After(after), oldest_first=True, limit=100):
        if int(msg.id) > sweep.oldest or (upto and int(msg.id) >= upto):
            return
        await _recover(sweep, msg)


async def _recover_unfinished(sweep: _Sweep, channel: Any, mid: int, msg: Any = None) -> bool:
    """Run ``mid``, which an earlier process heard in ``channel`` and did not finish; ``msg`` when a read just gave
    it. False when the transcript could not answer: nothing more of this chat until it can (INV-9)."""
    sweep.after = 0
    turn = sweep.state.turn_of(mid)
    if turn and (sweep.adapter.platform_message_is_held(turn) or in_durable_queue(sweep.adapter, turn)):
        sweep.skipped_held += 1
        return True  # its turn was stored over the restart with this message in it (``split_from_restored``)
    answered, present = already_taken(sweep.adapter, None, str(mid))
    if answered and not present and turn:
        answered, present = already_taken(sweep.adapter, None, str(turn))  # it ran inside that turn
    if present and any(sweep.adapter._session_store.owes_unanswered_notice(str(one)) for one in (mid, turn) if one):
        sweep.skipped_held += 1
        return True  # its turn was cut, will not resume, and nobody was told: unfinished until the chat is
    if answered and (present or mid <= sweep.stale):
        sweep.left_out += not present and mid <= sweep.oldest
        sweep.given_up += not present and mid > sweep.oldest
        sweep.state.settled([mid])
        return True
    if msg is None:
        found = [one async for one in channel.history(after=_After(mid - 1), oldest_first=True, limit=1)]
        if not found or int(found[0].id) != mid:
            sweep.state.settled([mid])  # deleted since
            return True
        msg = found[0]
    if turn:  # a steer's row names its message only in its text, which the chat's own session is asked for
        answered, present = already_taken(sweep.adapter, sweep.adapter._resolve_session_id_for_message(msg), str(turn))
        if present:
            sweep.state.settled([mid])
        if present or not answered:
            return answered
    return await _recover(sweep, msg) != _UNANSWERABLE


async def _read_span(sweep: _Sweep, channel: Any, after: int, upto: int, who: dict[str, Any]) -> int:
    """Every message after ``after``, oldest first, up to ``upto`` (the first one heard live again; 0: to the
    present). Each is recorded as read once it was dealt with. Returns the id it got to; 0 when the transcript could
    not answer for one: nothing more of this chat until it can (INV-9)."""
    if sweep.floor < sweep.oldest and after < sweep.oldest:
        await _count_left_out(sweep, channel, after, upto)
    if upto and upto <= sweep.oldest:
        return upto  # all of it too old to run: no request
    if not upto and getattr(channel, "guild", None) is not None and 0 < _newest_id(channel) <= after:
        return after  # nothing newer
    sweep.after, through = after, after
    # A read only ever stands at a message's own id: a wrong clock never becomes the place to read from. What was
    # left out as too old at the end of a chat is read again at the next start, and left out again.
    async for msg in channel.history(after=_After(max(after, sweep.oldest)), oldest_first=True, limit=None):
        if upto and int(msg.id) >= upto:
            break
        if await _recover(sweep, msg) == _UNANSWERABLE:
            return 0  # fail toward no-dup
        through = int(msg.id)
        sweep.state.read(channel.id, after, through, **who)
    return through


async def _read_tail(sweep: _Sweep, channel: Any, begin: int, holes: list[tuple[int, int]], pending: list[int],
                     heard: Iterable[int], who: dict[str, Any]) -> int:
    """The last minutes of a chat, from ``begin`` on, in one read and in the order typed: the unread spans, the
    ``pending`` messages, and one Discord skipped between two ``heard`` ones, which is in no span. Only what lies in
    a span is recorded as read: recorded beside the known part, it would make the rest of that an unread span, with
    the commands that finished there. Returns as ``_read_span`` does."""
    through, known = begin, set(heard)
    end = 0 if any(not upto for _after, upto in holes) else max(known)
    async for msg in channel.history(after=_After(max(begin, sweep.oldest)), oldest_first=True, limit=None):
        mid = int(msg.id)
        if end and mid > end:
            break
        after = next((first for first, upto in holes if first < mid and (not upto or mid < upto)), 0)
        if mid in pending:
            pending.remove(mid)
            if not await _recover_unfinished(sweep, channel, mid, msg):
                return 0
        elif mid not in known and (after or mid > sweep.stale):
            sweep.after = after
            if await _recover(sweep, msg) == _UNANSWERABLE:
                return 0
        if after:
            sweep.state.read(channel.id, after, mid, **who)
        through = mid
    return through


async def _read_chat(sweep: _Sweep, channel: Any, holes: list[tuple[int, int]], unfinished: Iterable[int] = (),
                     heard: Iterable[int] = ()) -> None:
    """The unread spans of ``channel`` and the messages an earlier process left unfinished there, oldest first."""
    sweep.channels += 1
    guild = getattr(channel, "guild", None)
    who = {"dm_user": getattr(getattr(channel, "recipient", None), "id", None), "guild_id": getattr(guild, "id", None)}
    pending, state = sorted(unfinished), sweep.state
    if heard and max(heard) > sweep.stale:
        begin = max(min(heard), sweep.stale)
        tail = [hole for hole in holes if not hole[1] or hole[1] > begin]
        begin = min([begin, *(after for after, _upto in tail)])
    else:
        begin, tail = 0, []

    async def due(before: int) -> bool:
        while pending and (not before or pending[0] <= before):
            if not await _recover_unfinished(sweep, channel, pending.pop(0)):
                return False
        return True

    def done(after: int, upto: int, through: int) -> None:
        if upto:
            state.read(channel.id, after, upto, **who)
        else:
            state.read_to_present(channel.id, sweep.generation, after, through=through, **who)

    for after, upto in holes:
        if (after, upto) in tail:
            continue
        if not (await due(after) and (through := await _read_span(sweep, channel, after, upto, who))):
            sweep.unanswerable_channels += 1
            return
        done(after, upto, through)
    if begin:
        if not (await due(begin) and (through := await _read_tail(sweep, channel, begin, tail, pending, heard, who))):
            sweep.unanswerable_channels += 1
            return
        for after, upto in tail:
            done(after, upto, through)
    if not await due(0):
        sweep.unanswerable_channels += 1


def _served(adapter: Any, channel: Any) -> bool:
    """The allow/ignore channel gates, BEFORE any history read: an unserved channel is never read."""
    if getattr(channel, "guild", None) is None:
        return True
    allowed, ignored = adapter._get_allowed_channels(), adapter._get_ignored_channels()
    keys = adapter._discord_channel_keys_from_channel(channel)
    if allowed and "*" not in allowed and not (keys & allowed):
        return False
    return not ("*" in ignored or (keys & ignored))


def _gone(exc: Exception) -> bool:
    """Discord says the chat cannot be read at all (deleted, left, closed to the bot): nothing to recover there."""
    return getattr(exc, "status", None) in (403, 404)


def _newest_id(channel: Any) -> int:
    try:
        return int(getattr(channel, "last_message_id", None) or 0)
    except (TypeError, ValueError):
        return 0


async def _seen_channel(sweep: _Sweep, cid: str, rec: dict[str, Any]) -> Optional[Any]:
    """The channel object to read for a chat with an entry, or None when there is nothing to read there."""
    client = sweep.adapter._client
    channel = client.get_channel(int(cid))
    # Nothing between two stretches of listening is unread, and no message was heard in the last minutes.
    only_newer = rec["holes"] == [(rec["c"], 0)] and not (rec["l"] and rec["c"] > sweep.stale)
    if channel is None:
        if only_newer and not (rec.get("u") or rec["o"] or sweep.long_away):
            guild = client.get_guild(int(rec["gid"])) if rec.get("gid") and hasattr(client, "get_guild") else None
            if guild is not None and not getattr(guild, "unavailable", False):
                # Every active thread and every channel the bot can read is in the cache of an available guild:
                # this one is archived, deleted or closed to the bot, and a new message would have un-archived it.
                sweep.state.read_to_present(cid, sweep.generation)
                return None
        channel = await client.fetch_channel(int(cid))  # a DM is never cached after a start
    # Nothing newer than the last message heard, and nothing unfinished: no request. Never for a DM, whose
    # newest message id is not known without one.
    if only_newer and not (rec["o"] or rec.get("u")) and 0 < _newest_id(channel) <= rec["c"]:
        sweep.state.read_to_present(cid, sweep.generation)
        return None
    return channel


async def _sweep_seen(sweep: _Sweep, chats: list[tuple[str, dict[str, Any]]]) -> None:
    for cid, rec in chats:
        # Per-chat fail-open: one bad chat never aborts the sweep; what it left unread stays so for the next one.
        try:
            channel = await _seen_channel(sweep, cid, rec)
            if channel is not None and _served(sweep.adapter, channel):
                await _read_chat(sweep, channel, rec["holes"], rec["o"], rec["l"])
        except Exception as exc:
            if _gone(exc):
                sweep.state.settled(rec["o"])
                sweep.state.read_to_present(cid, sweep.generation)
                continue
            sweep.unread_channels += 1
            logger.debug("[%s] backfill: chat %s sweep failed (fail-open)", sweep.adapter.name, cid, exc_info=True)


def _unseen_guild_channels(sweep: _Sweep, floor: int, known: set[str]) -> list[Any]:
    found = []
    for guild in getattr(sweep.adapter._client, "guilds", None) or ():
        for kind in ("text_channels", "voice_channels", "threads"):
            for channel in getattr(guild, kind, None) or ():
                if str(channel.id) not in known and _newest_id(channel) > floor and _served(sweep.adapter, channel):
                    found.append(channel)
    return sorted(found, key=_newest_id, reverse=True)


async def _unseen_dms(sweep: _Sweep, known: set[str], done: set[str], dm_users: set[str]) -> list[Any]:
    """The DM channel of each allowlisted user id that no entry names yet."""
    client, state = sweep.adapter._client, sweep.state
    if not hasattr(client, "create_dm"):
        return []
    users = {uid for uid in (getattr(sweep.adapter, "_allowed_user_ids", None) or ()) if str(uid).isdigit()}
    found = []
    for uid in sorted(users - dm_users):
        try:
            channel = await client.create_dm(_After(int(uid)))  # returns the existing DM when there is one
        except Exception as exc:
            sweep.unread_channels += not _gone(exc)  # a person the bot cannot message has no DM to read
            logger.debug("[%s] backfill: DM of user %s not opened", sweep.adapter.name, uid, exc_info=True)
            continue
        if str(channel.id) in known:
            state.note_dm_user(channel.id, uid)  # no second look next time
        elif str(channel.id) not in done:
            found.append(channel)
    return found


async def _sweep_unseen(sweep: _Sweep, floor: int, known: set[str], done: set[str], dm_users: set[str]) -> set[str]:
    """Chats first used while the gateway was away. Returns the ids it read. ``known`` and ``dm_users`` are
    from when the gap opened: a chat first heard live since still has its earlier messages unread."""
    failed = sweep.unread_channels
    channels = _unseen_guild_channels(sweep, floor, known | done) + await _unseen_dms(sweep, known, done, dm_users)
    for channel in channels:
        try:
            await _read_chat(sweep, channel, [(floor, 0)])
        except Exception as exc:
            sweep.unread_channels += not _gone(exc)
            logger.debug("[%s] backfill: new chat %s sweep failed (fail-open)", sweep.adapter.name, channel.id,
                         exc_info=True)
    if sweep.unread_channels == failed:
        sweep.state.close_floor(sweep.generation)
    return {str(channel.id) for channel in channels}


async def _sweep_window(sweep: _Sweep, channel_id: str, anchor: Any, restart_anchor: Any, limit: int) -> None:
    """One channel of the older active-channel map: the look-back window, at most ``limit`` messages a span."""
    adapter = sweep.adapter
    try:
        channel = adapter._client.get_channel(int(channel_id)) if adapter._client else None
        if channel is None and adapter._client is not None:
            try:
                channel = await adapter._client.fetch_channel(int(channel_id))
            except Exception:
                logger.debug("[%s] backfill: channel %s not fetched", adapter.name, channel_id, exc_info=True)
        if channel is None or not _served(adapter, channel):
            return
        sweep.channels += 1
        sweep.after = 0
        # Oldest first, so re-injection order == execution order (INV-5).
        candidates, read_ok = await read_missed_window(
            channel, anchor=anchor, restart_anchor=restart_anchor, limit=limit)
        sweep.unread_channels += not read_ok
        for msg in candidates:
            if await _recover(sweep, msg) == _UNANSWERABLE:
                sweep.unanswerable_channels += 1
                break
    except Exception:
        sweep.unread_channels += 1
        logger.debug("[%s] backfill: channel %s sweep failed (fail-open)", adapter.name, channel_id, exc_info=True)


async def _sweep_windows(sweep: _Sweep, now: float, done: set[str]) -> None:
    adapter, state = sweep.adapter, sweep.state
    lookback_s = adapter._discord_restart_backfill_lookback_seconds()
    anchor = adapter._restart_backfill_anchor_snowflake(now, lookback_s)
    restart_anchor = adapter._restart_backfill_anchor_snowflake(now, lookback_s, outage=False)
    channel_ids = state.recent_channels(lookback_s, now=now)
    # Channels quiet for longer than the look-back can still hold a message sent DURING the restart: add the
    # known ones the client cache says hold a message newer than the anchor (cache-only, no REST, no scan).
    channel_ids = channel_ids + adapter._restart_backfill_quiet_channel_ids(anchor, exclude=set(channel_ids), now=now)
    channel_ids = [cid for cid in channel_ids if cid not in done]
    for channel_id in channel_ids[:adapter._discord_restart_backfill_max_channels()]:
        await _sweep_window(sweep, channel_id, anchor, restart_anchor, adapter._discord_restart_backfill_limit())


async def run(adapter: Any, *, now: float) -> None:
    """One sweep, single-flight."""
    if not adapter._discord_restart_backfill():
        return
    # INV-9 (fail toward no-dup): with no session store wired there is no authority on what already ran, and
    # recovering would re-inject turns that were processed. Skip the whole sweep.
    if getattr(adapter, "_session_store", None) is None:
        logger.debug("[%s] backfill: no session store — skipping (INV-9 fail toward no-dup)", adapter.name)
        return
    if adapter._restart_backfill_lock.locked():
        return  # a concurrent sweep (reconnect flap) is already running (INV-6)
    async with adapter._restart_backfill_lock:
        sweep = _Sweep(adapter)
        state = sweep.state
        losses = state.connection_losses
        await split_from_restored(adapter)
        sweep.generation, sweep.floor, chats = state.open_chats()
        floor = sweep.floor
        sweep.oldest, sweep.stale = snowflake_at(now - RUN_WITHIN_S), snowflake_at(now - UNFINISHED_WITHIN_S)
        sweep.long_away = not floor or now - epoch_of(floor) >= _ARCHIVE_AFTER_S
        known, dm_users = state.known_chat_ids(), state.dm_user_ids()
        if adapter._client is not None:
            await _tell_cut_commands(sweep)
            await _sweep_seen(sweep, chats)
        done = {cid for cid, _rec in chats}
        if floor and adapter._client is not None:
            done |= await _sweep_unseen(sweep, floor, known, done, dm_users)
        await _sweep_windows(sweep, now, done | known)
        # One content-free summary line (privacy AC-12). ``reinject_attempts`` is an upper bound on what ran.
        loud = (sweep.left_out or sweep.given_up or sweep.reinject_attempts or sweep.reinject_failed
                or sweep.unanswerable_channels)
        logger.log(
            logging.WARNING if loud else logging.INFO,
            "[%s] PHASE=restart_backfill channels=%d reinject_attempts=%d skipped_in_transcript=%d "
            "skipped_held=%d reinject_failed=%d unanswerable_channels=%d unread_channels=%d "
            "unfinished_over_15m=%d left_out_over_24h=%d",
            adapter.name, sweep.channels, sweep.reinject_attempts, sweep.skipped_in_transcript,
            sweep.skipped_held, sweep.reinject_failed, sweep.unanswerable_channels, sweep.unread_channels,
            sweep.given_up, sweep.left_out,
        )
        state.mark_outage_swept(losses, floor=now - adapter._discord_restart_backfill_lookback_seconds(),
                                recovered=sweep.recovered)
        # On disk now, not at the writer's next turn (10 s): a process killed sooner than that after every start
        # read the same messages again at each one, 60 more per start in a kill run (786 at the 13th).
        await asyncio.to_thread(state.flush)