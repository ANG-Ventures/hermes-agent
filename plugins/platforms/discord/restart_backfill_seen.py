"""What this gateway last heard in each chat, and what it heard and has not finished, in the restart-recovery state file.

The reconnect sweep (``restart_backfill_sweep``) reads each chat forward from the last message heard there, so how
long the process was away and how much was said meanwhile do not decide what is recovered. A message heard live is
known by id, not by age: one this gateway took and did not finish is run by the next process however long it waited,
and one it finished without a transcript row (a command, a typed answer or approval, one a gate refused) never is.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_DISCORD_EPOCH_MS = 1420070400000


def snowflake_at(epoch_s: float) -> int:
    return max(int(epoch_s * 1000) - _DISCORD_EPOCH_MS, 0) << 22


def epoch_of(message_id: int) -> float:
    return ((message_id >> 22) + _DISCORD_EPOCH_MS) / 1000


def _as_id(raw: Any) -> int:
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 0


def _entry() -> dict[str, Any]:
    return {"c": 0, "g": 0, "o": set()}


class SeenChatsState:
    """Per chat: the newest message id heard (``c``), where an unfinished read goes on from (``g``, 0 when the chat
    is read to the present) and the ids an earlier process heard and did not finish (``o``, stored as ``h`` together
    with the ones this process holds).

    A base for the state class that owns ``_lock`` and the ``_writer`` persisting ``_seen_snapshot()``. A gap opens
    for every chat when the process starts and on every new Discord session, and closes when a sweep has read the
    chat to the present. Stores chat, user and guild ids and message ids: no content.
    """

    _MAX_SEEN = 500
    _MAX_HELD = 2000    # ids heard and not finished, over all chats; past it the oldest is forgotten
    _MAX_TAKEN = 20000  # ids this process remembers having heard or run
    _lock: Any
    _writer: Any

    def _init_seen(self) -> None:
        self._seen: dict[str, dict[str, Any]] = {}
        self._seen_max = 0   # the newest message id heard in any chat; before any, when Discord first connected
        self._first = 0      # when Discord first connected: nothing from before it is read
        self._floor = 0      # where to read a chat with no entry from; 0 when no gap is open
        self._gap_gen = 0    # counts gap openings, so a sweep can tell that a session began while it ran
        self._known: set[str] = set()         # the chats with an entry when the newest gap opened
        self._held: dict[int, str] = {}       # message id -> chat: heard or run by this process, not finished
        self._taken: OrderedDict[int, None] = OrderedDict()  # every id this process heard live or ran

    def _load_seen(self, raw: Any, now: float) -> None:
        if not isinstance(raw, dict):
            return
        # An id later than now was stored under a wrong clock: read as now, or nothing is recovered until then.
        limit = snowflake_at(now)
        chats = raw.get("chats")
        for cid, rec in (chats.items() if isinstance(chats, dict) else ()):
            if not isinstance(rec, dict) or not _as_id(rec.get("c")):
                continue
            entry: dict[str, Any] = {**_entry(), "c": min(_as_id(rec.get("c")), limit),
                                     "g": min(_as_id(rec.get("g")), limit)}
            unfinished = rec.get("h")
            entry["o"] = {_as_id(mid) for mid in (unfinished if isinstance(unfinished, list) else ())} - {0}
            for key in ("u", "gid"):
                if rec.get(key):
                    entry[key] = str(rec[key])
            self._seen[str(cid)] = entry
        self._seen_max = min(_as_id(raw.get("max")), limit)
        self._floor = min(_as_id(raw.get("floor")), limit)
        self._first = min(_as_id(raw.get("first")), limit)
        self._open_gaps_locked()  # the process was away

    def _seen_snapshot(self) -> dict[str, Any]:
        """Caller holds the lock."""
        if not self._seen and not self._seen_max:
            return {}
        chats: dict[str, dict[str, Any]] = {}
        for cid, rec in self._seen.items():
            chats[cid] = {key: value for key, value in rec.items() if key != "o"}
            if rec["o"]:
                chats[cid]["h"] = sorted(rec["o"])
        for mid, cid in self._held.items():
            if cid in chats:
                chats[cid]["h"] = sorted({*chats[cid].get("h", ()), mid})
        return {"seen": {"chats": chats, "max": self._seen_max, "floor": self._floor, "first": self._first}}

    def _open_gaps_locked(self) -> None:
        self._gap_gen += 1
        self._known = set(self._seen)
        for rec in self._seen.values():
            rec["g"] = rec["g"] or max(rec["c"], self._first)
        if not self._floor and self._seen_max:
            self._floor = max(self._seen_max, self._first)

    def _bound_seen_locked(self) -> None:
        over = len(self._seen) - self._MAX_SEEN
        if over <= 0:
            return
        # A chat with something unread or unfinished is kept before a settled one; among equals the one heard
        # longest ago goes.
        for cid, _rec in sorted(self._seen.items(), key=lambda kv: (bool(kv[1]["g"] or kv[1]["o"]), kv[1]["c"]))[:over]:
            del self._seen[cid]

    def adopt(self, earlier: "SeenChatsState") -> None:
        """``earlier`` belonged to the adapter instance this one replaces in the same process (the gateway builds
        a new one to reconnect): what that one heard, ran and still holds is not unfinished work of a dead process."""
        with earlier._lock:
            taken, held = list(earlier._taken), dict(earlier._held)
        with self._lock:
            self._taken.update(dict.fromkeys(taken))
            self._held.update(held)
            for rec in self._seen.values():
                rec["o"] -= held.keys()

    def open_gaps(self, now: float) -> None:
        """A new Discord session began: whatever was typed since each chat's last heard message may be unread."""
        with self._lock:
            if self._seen_max:
                self._open_gaps_locked()
            else:
                # The first connection ever: a start after it has a floor even when no message came in between.
                self._seen_max = self._first = snowflake_at(now)
                self._known = set(self._seen)
        self._writer.schedule()

    def note_message(self, message: Any, *, hold: bool = True) -> bool:
        """Record a message Discord delivered, before any gate; with ``hold``, as not finished until ``settled``.
        True when this process now holds it and did not before. Loop-safe; never raises into the inbound path."""
        try:
            channel = message.channel
            guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
            user = None
            if guild is None:
                author = getattr(message, "author", None)
                person = getattr(channel, "recipient", None) or (None if getattr(author, "bot", False) else author)
                user = getattr(person, "id", None)
            return self.note_seen(channel.id, message.id, dm_user=user, guild_id=getattr(guild, "id", None), hold=hold)
        except Exception:
            logger.debug("could not record the last message heard", exc_info=True)
            return False

    def note_seen(self, channel_id: Any, message_id: Any, *, dm_user: Any = None, guild_id: Any = None,
                  hold: bool = False) -> bool:
        cid, mid = str(channel_id), _as_id(message_id)
        if not mid:
            return False
        with self._lock:
            rec = self._seen.get(cid)
            if rec is None:
                # First heard while the floor is open: what was typed there before this message is unread.
                rec = self._seen[cid] = {**_entry(), "g": self._floor}
            rec["c"] = max(rec["c"], mid)
            if dm_user:
                rec["u"] = str(dm_user)
            if guild_id:
                rec["gid"] = str(guild_id)
            self._seen_max = max(self._seen_max, mid)
            held = hold and mid not in self._taken
            if hold or mid > 1:
                self._take_locked(cid, mid, hold=held)
            self._bound_seen_locked()
        self._writer.schedule()
        return held

    def _take_locked(self, cid: str, mid: int, *, hold: bool) -> None:
        self._taken[mid] = None
        while len(self._taken) > self._MAX_TAKEN:
            self._taken.popitem(last=False)
        rec = self._seen.get(cid)
        if rec is not None:
            rec["o"].discard(mid)
        if hold:
            self._held[mid] = cid
            while len(self._held) > self._MAX_HELD:
                del self._held[min(self._held)]

    def note_read(self, message: Any) -> None:
        """A sweep is about to run this command: the chat is read up to it, whatever the command does."""
        self.note_message(message, hold=False)
        with self._lock:
            rec = self._seen.get(str(message.channel.id))
            if rec is not None and 0 < rec["g"] < int(message.id):
                rec["g"] = int(message.id)

    def take(self, channel_id: Any, message_id: Any) -> None:
        """A sweep is about to run this message: this process holds it from now on."""
        with self._lock:
            self._take_locked(str(channel_id), _as_id(message_id), hold=True)
        self._writer.schedule()

    def taken(self, message_id: Any) -> bool:
        """This process heard the message live or ran it: no sweep of this process gives it again."""
        with self._lock:
            return _as_id(message_id) in self._taken

    def settled(self, message_ids: Iterable[Any]) -> bool:
        """These messages are finished (a transcript row, an answer intake consumed, a gate's refusal): no later
        start runs them. True when one of them was open."""
        ids = {_as_id(mid) for mid in message_ids} - {0}
        with self._lock:
            found = False
            for mid in ids:
                found = self._held.pop(mid, None) is not None or found
            for rec in self._seen.values():
                if rec["o"] & ids:
                    rec["o"] -= ids
                    found = True
        if found:
            self._writer.schedule()
        return found

    def unfinished(self, channel_id: Any, message_id: Any) -> None:
        """A sweep's run of this message raised: the next sweep tries it again."""
        cid, mid = str(channel_id), _as_id(message_id)
        with self._lock:
            self._held.pop(mid, None)
            self._taken.pop(mid, None)
            if cid in self._seen:
                self._seen[cid]["o"].add(mid)
        self._writer.schedule()

    def open_chats(self) -> tuple[int, int, list[tuple[str, dict[str, Any]]]]:
        """``(generation, floor, chats with something unread or unfinished)``, the chat heard most recently first."""
        with self._lock:
            chats = [(cid, {**rec, "o": set(rec["o"])}) for cid, rec in self._seen.items() if rec["g"] or rec["o"]]
            chats.sort(key=lambda kv: kv[1]["c"], reverse=True)
            return self._gap_gen, self._floor, chats

    def known_chat_ids(self) -> set[str]:
        """The chats that had an entry when the newest gap opened: one first heard since still has its earlier
        messages unread."""
        with self._lock:
            return set(self._known)

    def dm_user_ids(self) -> set[str]:
        with self._lock:
            return {rec["u"] for cid, rec in self._seen.items() if rec.get("u") and cid in self._known}

    def settle(self, channel_id: Any, generation: int, *, through: int, gap: int = 0,
               dm_user: Any = None, guild_id: Any = None) -> None:
        """A sweep read the chat up to ``through``. ``gap`` is where the next read starts: 0 when the chat was read
        to the present. A session that began after the sweep took ``generation`` keeps a gap open either way."""
        cid = str(channel_id)
        with self._lock:
            rec = self._seen.get(cid)
            if rec is None:
                if not through and not gap:
                    return
                rec = self._seen[cid] = _entry()
            if generation != self._gap_gen and not gap:
                gap = through or rec["g"]  # what the new session lost comes after what this sweep read
            rec["c"] = max(rec["c"], through)
            rec["g"] = gap
            if dm_user:
                rec["u"] = str(dm_user)
            if guild_id:
                rec["gid"] = str(guild_id)
            self._bound_seen_locked()
        self._writer.schedule()

    def close_floor(self, generation: int) -> None:
        """Every chat without an entry was looked at since the gap opened."""
        with self._lock:
            if generation != self._gap_gen:
                return
            self._floor = 0
        self._writer.schedule()
