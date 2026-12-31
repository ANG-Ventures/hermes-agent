"""The reconnect sweep: read what was typed while this gateway was not listening and run each message once.

Three sources, in this order:

1. Chats with a stored last-seen message id (``restart_backfill_seen``): read forward from it, page after page,
   to the present, however many messages that is.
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

Cost at start, one request in flight at a time through discord.py's rate limiter: a guild chat costs a request
(one per 100 messages to read) only when it has a message newer than the last one seen there, or was in use in
the five minutes before the gateway was last heard; a known DM costs two (open the channel, read it); an
allowlisted user with no known DM costs two, once; and when nothing was heard for an hour, each known guild chat
that is not in the cache (an archived thread) costs one to look at; and when nothing was heard for ``RUN_WITHIN_S``,
each chat read costs one more, to count what is left out. The transcript stays the authority on what already ran (INV-1).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Optional

from plugins.platforms.discord.restart_backfill_seen import epoch_of, snowflake_at
from plugins.platforms.discord.restart_backfill_window import already_taken, read_missed_window

logger = logging.getLogger(__name__)

_SETTLED, _IN_FLIGHT, _UNANSWERABLE = "settled", "in_flight", "unanswerable"
# Discord's shortest thread auto-archive. A thread written to while the gateway was away for less than this is
# still active, so in the cache; past it the thread can be archived again with the message unread.
_ARCHIVE_AFTER_S = 3600.0
# A message older than this when the sweep reads it is not run. It also keeps every read inside what the holder
# remembers of the messages it took (7 days, ``fabric.connector.buffer.KEEP_S``).
RUN_WITHIN_S = 86400.0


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
    long_away: bool = True
    channels: int = 0
    reinject_attempts: int = 0
    skipped_in_transcript: int = 0
    skipped_held: int = 0
    reinject_failed: int = 0
    unanswerable_channels: int = 0
    unread_channels: int = 0
    left_out: int = 0

    @property
    def state(self) -> Any:
        return self.adapter._restart_recovery

    @property
    def recovered(self) -> bool:
        return not (self.reinject_failed or self.unanswerable_channels or self.unread_channels)


async def _recover(sweep: _Sweep, msg: Any) -> str:
    """Re-inject ``msg`` through the normal inbound path unless a session already holds it."""
    adapter = sweep.adapter
    # Skip system / self / banner / other-bot (INV-2).
    if not adapter._history_message_is_conversational(msg):
        return _SETTLED
    own_id = getattr(getattr(adapter._client, "user", None), "id", None)
    if getattr(getattr(msg, "author", None), "id", None) == own_id:
        return _SETTLED
    msg_id = str(getattr(msg, "id", ""))
    # Held by the gateway already (a restart follow-up replayed from the spool / a restored /queue item): not
    # in the transcript yet, but not missed either. Recovering it would deliver it twice.
    if adapter.platform_message_is_held(msg_id):
        sweep.skipped_held += 1
        return _SETTLED
    session_id = adapter._resolve_session_id_for_message(msg)
    # INV-9: recover ONLY on a positive "absent" answer.
    answered, present = already_taken(adapter, session_id, msg_id)
    if not answered:
        return _UNANSWERABLE
    if present:
        sweep.skipped_in_transcript += 1
        return _SETTLED
    if int(msg.id) <= sweep.oldest:
        sweep.left_out += 1
        return _SETTLED
    command = adapter._typed_command(msg)
    if command:
        # No transcript will say it ran, and it may end this process (``/restart``): on disk before it runs, so no
        # later start runs it again. One whose dispatch raises is not retried.
        sweep.state.note_message(msg)
        await asyncio.to_thread(sweep.state.flush)
    # The FULL normal handler (INV-4): the same dedup / self / system / bot / allowlist / mention gates as a live
    # message. A raised re-inject leaves the message absent from the transcript, so the next sweep finds it
    # (INV-8). ``reinject_attempts`` counts attempts: a gate can refuse without raising.
    try:
        admitted = await adapter._dispatch_incoming_message(msg)
        sweep.reinject_attempts += 1
    except Exception:
        sweep.reinject_failed += 1
        logger.debug("[%s] backfill: re-inject failed for msg %s", adapter.name, msg_id, exc_info=True)
        return _IN_FLIGHT
    return _IN_FLIGHT if admitted is True and not command else _SETTLED


async def _count_left_out(sweep: _Sweep, channel: Any, after: int) -> None:
    """Count what was typed in ``channel`` after ``after`` and is too old to run: one request, so at most 100."""
    async for msg in channel.history(after=_After(after), oldest_first=True, limit=100):
        if int(msg.id) > sweep.oldest:
            return
        await _recover(sweep, msg)


async def _read_forward(sweep: _Sweep, channel: Any, anchor: int, seen: int = 0) -> None:
    """Every message of ``channel`` after ``anchor``, oldest first, to the present; then record how far the chat
    is settled. A message that was admitted is not in the transcript yet: the gap stays open just before it,
    and the next sweep reads from there (what has landed by then is skipped). ``seen`` is the newest message
    heard before the gap opened: a typed command up to it ran when it came and is not run again."""
    sweep.channels += 1
    if sweep.floor < sweep.oldest and max(anchor, seen) < sweep.oldest:
        await _count_left_out(sweep, channel, max(anchor, seen))
    through = previous = anchor = max(anchor, sweep.oldest)
    gap = 0
    async for msg in channel.history(after=_After(anchor), oldest_first=True, limit=None):
        ran = int(msg.id) <= seen and sweep.adapter._typed_command(msg)
        outcome = _SETTLED if ran else await _recover(sweep, msg)
        if outcome == _UNANSWERABLE:
            # Fail toward no-dup: nothing more of this chat until the transcript can answer (INV-9).
            sweep.unanswerable_channels += 1
            gap = gap or previous
            break
        if outcome == _IN_FLIGHT:
            gap = gap or previous
        through = previous = int(msg.id)
    guild = getattr(channel, "guild", None)
    sweep.state.settle(channel.id, sweep.generation, through=through, gap=gap, pending=bool(gap),
                       dm_user=getattr(getattr(channel, "recipient", None), "id", None),
                       guild_id=getattr(guild, "id", None))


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
    if channel is None:
        if not rec.get("u") and not sweep.long_away:
            guild = client.get_guild(int(rec["gid"])) if rec.get("gid") and hasattr(client, "get_guild") else None
            if guild is not None and not getattr(guild, "unavailable", False):
                # Every active thread and every channel the bot can read is in the cache of an available guild:
                # this one is archived, deleted or closed to the bot, and a new message would have un-archived it.
                sweep.state.settle(cid, sweep.generation, through=rec["c"])
                return None
        channel = await client.fetch_channel(int(cid))  # a DM is never cached after a start
    # Nothing newer than what was seen, and that was seen too long before the gap opened to be still unstored
    # (or the read would start at it). Never for a gap left before a message still in flight, nor for a DM:
    # one request there finds a message that waited behind a long turn.
    if not (rec.get("p") or rec.get("u")) and 0 < _newest_id(channel) <= rec["c"] and (rec["c"] == rec["g"] or rec["c"] <= sweep.floor):
        sweep.state.settle(cid, sweep.generation, through=rec["c"])
        return None
    return channel


async def _sweep_seen(sweep: _Sweep, chats: list[tuple[str, dict[str, Any]]]) -> None:
    for cid, rec in chats:
        # Per-chat fail-open: one bad chat never aborts the sweep; its gap stays open for the next one.
        try:
            channel = await _seen_channel(sweep, cid, rec)
            if channel is not None and _served(sweep.adapter, channel):
                await _read_forward(sweep, channel, rec["g"], rec["s"])
        except Exception as exc:
            if _gone(exc):
                sweep.state.settle(cid, sweep.generation, through=rec["c"])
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


async def _unseen_dms(sweep: _Sweep, known: set[str], dm_users: set[str]) -> list[Any]:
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
            state.note_seen(channel.id, 1, dm_user=uid)  # the entry learns its user; no second look next time
        else:
            found.append(channel)
    return found


async def _sweep_unseen(sweep: _Sweep, floor: int, known: set[str], dm_users: set[str]) -> set[str]:
    """Chats first used while the gateway was away. Returns the ids it read. ``known`` and ``dm_users`` are
    from before the sweep: a chat first heard live while it ran still has its earlier messages unread."""
    failed = sweep.unread_channels
    channels = _unseen_guild_channels(sweep, floor, known) + await _unseen_dms(sweep, known, dm_users)
    for channel in channels:
        try:
            await _read_forward(sweep, channel, floor)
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
        sweep.generation, sweep.floor, chats = state.open_chats()
        floor = sweep.floor
        sweep.oldest = snowflake_at(now - RUN_WITHIN_S)
        sweep.long_away = not floor or now - epoch_of(floor) >= _ARCHIVE_AFTER_S
        known, dm_users = state.seen_chat_ids(), state.dm_user_ids()
        if adapter._client is not None:
            await _sweep_seen(sweep, chats)
        done = {cid for cid, _rec in chats}
        if floor and adapter._client is not None:
            done |= await _sweep_unseen(sweep, floor, known, dm_users)
        await _sweep_windows(sweep, now, done | state.seen_chat_ids())
        # One content-free summary line (privacy AC-12). ``reinject_attempts`` is an upper bound on what ran.
        loud = sweep.left_out or sweep.reinject_attempts or sweep.reinject_failed or sweep.unanswerable_channels
        logger.log(
            logging.WARNING if loud else logging.INFO,
            "[%s] PHASE=restart_backfill channels=%d reinject_attempts=%d skipped_in_transcript=%d "
            "skipped_held=%d reinject_failed=%d unanswerable_channels=%d unread_channels=%d "
            "left_out_over_24h=%d",
            adapter.name, sweep.channels, sweep.reinject_attempts, sweep.skipped_in_transcript,
            sweep.skipped_held, sweep.reinject_failed, sweep.unanswerable_channels, sweep.unread_channels, sweep.left_out,
        )
        state.mark_outage_swept(losses, floor=now - adapter._discord_restart_backfill_lookback_seconds(),
                                recovered=sweep.recovered)
