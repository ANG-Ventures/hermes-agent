"""What this gateway last saw in each chat, kept in the restart-recovery state file.

The reconnect sweep (``restart_backfill_sweep``) reads each chat forward from here, so how long the process was
away and how much was said meanwhile do not decide what is recovered.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

# A message can be seen and not yet stored when the process dies (text batching, a turn in flight, the up-to-180 s
# drain), so a gap opens this far before the last message seen. Re-reading is safe: the transcript says what ran.
SEEN_MARGIN_MS = 300_000
_DISCORD_EPOCH_MS = 1420070400000


def before_margin(message_id: int) -> int:
    """The snowflake ``SEEN_MARGIN_MS`` before ``message_id``."""
    return max(message_id - (SEEN_MARGIN_MS << 22), 1)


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
    return {"c": 0, "g": 0}


class SeenChatsState:
    """Per chat: the newest message id seen (``c``) and, while part of it may be unread, where to read from (``g``).

    A base for the state class that owns ``_lock`` and the ``_writer`` persisting ``_seen_snapshot()``. A gap opens
    for every chat when the process starts and on every new Discord session, and closes when a sweep has read the
    chat to the present and left nothing in flight. Stores chat, user and guild ids and message ids: no content.
    """

    _MAX_SEEN = 500
    _lock: Any
    _writer: Any

    def _init_seen(self) -> None:
        self._seen: dict[str, dict[str, Any]] = {}
        self._seen_max = 0   # the newest message id seen in any chat; before any, when Discord first connected
        self._stored = 0     # the process outlived this message by the margin: nothing up to it is unstored
        self._floor = 0      # where to read a chat with no entry from; 0 when no gap is open
        self._gap_gen = 0    # counts gap openings, so a sweep can tell that a session began while it ran

    def _load_seen(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        chats = raw.get("chats")
        for cid, rec in (chats.items() if isinstance(chats, dict) else ()):
            if not isinstance(rec, dict) or not _as_id(rec.get("c")):
                continue
            entry: dict[str, Any] = {"c": _as_id(rec.get("c")), "g": _as_id(rec.get("g"))}
            for key in ("u", "gid"):
                if rec.get(key):
                    entry[key] = str(rec[key])
            self._seen[str(cid)] = entry
        self._seen_max = _as_id(raw.get("max"))
        self._floor = _as_id(raw.get("floor"))
        self._stored = _as_id(raw.get("stored"))
        self._open_gaps_locked()  # the process was away

    def _seen_snapshot(self) -> dict[str, Any]:
        """Caller holds the lock."""
        if not self._seen and not self._seen_max:
            return {}
        return {"seen": {"chats": {cid: dict(rec) for cid, rec in self._seen.items()},
                         "max": self._seen_max, "floor": self._floor, "stored": self._stored}}

    def _open_gaps_locked(self) -> None:
        self._gap_gen += 1
        # The margin re-reads messages, and a typed command is in no transcript: it runs again. So only a chat
        # whose last message may be unstored gets it; any other is read from that message on.
        stored = max(self._stored, before_margin(self._seen_max))
        for rec in self._seen.values():
            if not rec["g"]:
                rec["g"] = rec["c"] if rec["c"] <= stored else before_margin(rec["c"])
        if not self._floor and self._seen_max:
            self._floor = before_margin(self._seen_max)

    def _bound_seen_locked(self) -> None:
        over = len(self._seen) - self._MAX_SEEN
        if over <= 0:
            return
        # A chat with an open gap is kept before a settled one; among equals the one seen longest ago goes.
        for cid, _rec in sorted(self._seen.items(), key=lambda kv: (bool(kv[1]["g"]), kv[1]["c"]))[:over]:
            del self._seen[cid]

    def open_gaps(self, now: float) -> None:
        """A new Discord session began: whatever was typed since each chat's last seen message may be unread."""
        with self._lock:
            if self._seen_max:
                self._open_gaps_locked()
            else:
                # The first connection ever: nothing before it is read, and a start after it has a floor even
                # when no message came in between.
                self._seen_max = snowflake_at(now)
        self._writer.schedule()

    def note_stored(self, message_id: int) -> None:
        with self._lock:
            self._stored = max(self._stored, message_id)
        self._writer.schedule()

    def note_message(self, message: Any) -> None:
        """Record a message Discord delivered, before any gate. Loop-safe; never raises into the inbound path."""
        try:
            channel = message.channel
            guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
            user = None
            if guild is None:
                author = getattr(message, "author", None)
                person = getattr(channel, "recipient", None) or (None if getattr(author, "bot", False) else author)
                user = getattr(person, "id", None)
            self.note_seen(channel.id, message.id, dm_user=user, guild_id=getattr(guild, "id", None))
            asyncio.get_running_loop().call_later(SEEN_MARGIN_MS / 1000, self.note_stored, _as_id(message.id))
        except Exception:
            logger.debug("could not record the last message seen", exc_info=True)

    def note_seen(self, channel_id: Any, message_id: Any, *, dm_user: Any = None, guild_id: Any = None) -> None:
        cid, mid = str(channel_id), _as_id(message_id)
        if not mid:
            return
        with self._lock:
            rec = self._seen.get(cid)
            if rec is None:
                # First heard while the floor is open: what was typed there before this message is unread.
                rec = self._seen[cid] = {"c": 0, "g": self._floor}
            rec["c"] = max(rec["c"], mid)
            if dm_user:
                rec["u"] = str(dm_user)
            if guild_id:
                rec["gid"] = str(guild_id)
            self._seen_max = max(self._seen_max, mid)
            self._bound_seen_locked()
        self._writer.schedule()

    def open_chats(self) -> tuple[int, int, list[tuple[str, dict[str, Any]]]]:
        """``(generation, floor, chats with an open gap)``, the chat seen most recently first."""
        with self._lock:
            chats = [(cid, dict(rec)) for cid, rec in self._seen.items() if rec["g"]]
            chats.sort(key=lambda kv: kv[1]["c"], reverse=True)
            return self._gap_gen, self._floor, chats

    def seen_chat_ids(self) -> set[str]:
        with self._lock:
            return set(self._seen)

    def dm_user_ids(self) -> set[str]:
        with self._lock:
            return {rec["u"] for rec in self._seen.values() if rec.get("u")}

    def settle(self, channel_id: Any, generation: int, *, through: int, gap: int = 0,
               dm_user: Any = None, guild_id: Any = None) -> None:
        """A sweep read the chat up to ``through``. ``gap`` is where the next read starts: 0 when nothing is left
        in flight. A session that began after the sweep took ``generation`` keeps a gap open either way."""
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
