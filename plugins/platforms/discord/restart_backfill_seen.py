"""What this gateway heard and read in each chat, and what it heard and has not finished, in the restart-recovery
state file.

The reconnect sweep (``restart_backfill_sweep``) reads only what lies outside the ranges of message ids this gateway
heard live or an earlier sweep read, so how long the process was away and how much was said meanwhile do not decide
what is recovered. A message heard live is known by id, not by age or by where a read stands: one this gateway took
and did not finish is run by the next process however long it waited, and one it finished without a transcript row
(a command, a typed answer or approval, one a gate refused) never is, also when a read of its chat failed or was cut
before it.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable

from gateway.platforms.helpers import machine_boot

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


def _entry(newest: int, *, tail: bool = False) -> dict[str, Any]:
    return {"c": newest, "r": [[newest, newest]], "g": tail, "o": set(), "l": []}


def _ranges(raw: Any, newest: int, limit: int) -> list[list[int]]:
    """The stored ranges when they are in order and end at ``newest``; else the chat counts as heard up to
    ``newest`` and no further back: a damaged record never sends a read back over what was heard live."""
    whole = [[newest, newest]]
    if not isinstance(raw, list):
        return whole
    ranges: list[list[int]] = []
    for pair in raw:
        if not (isinstance(pair, list) and len(pair) == 2):
            return whole
        first, last = min(_as_id(pair[0]), limit), min(_as_id(pair[1]), limit)
        if not first or first > last or (ranges and first <= ranges[-1][1]):
            return whole
        ranges.append([first, last])
    return ranges if ranges and ranges[-1][1] == newest else whole


def _heard(raw: Any, newest: int) -> list[int]:
    """The stored list of ids heard one by one when it is in order and ends by ``newest``; else nothing to check."""
    ids = [_as_id(mid) for mid in raw] if isinstance(raw, list) else []
    return ids if ids and ids[0] and ids[-1] <= newest and all(a < b for a, b in zip(ids, ids[1:])) else []


def _who(message: Any) -> tuple[Any, Any]:
    """``(the person whose DM it is, the guild id)`` of a message's chat; one of them is None."""
    channel = message.channel
    guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
    if guild is not None:
        return None, getattr(guild, "id", None)
    author = getattr(message, "author", None)
    person = getattr(channel, "recipient", None) or (None if getattr(author, "bot", False) else author)
    return getattr(person, "id", None), None


class SeenChatsState:
    """Per chat: the newest message id heard or read (``c``); the ranges of ids this gateway heard live or a sweep
    read (``r``, in order, the last one ending at ``c``; what lies between two of them was typed while nobody
    listened and is unread; stored only when there is more than one); whether what comes after ``c`` is unread
    (``g``, set for every chat when a gap opens, so never stored); the ids an earlier process heard and did not
    finish (``o``, stored as ``h`` together with the ones this process holds); and the ids heard one by one in the
    last ``_CHECK_S`` (``l``): Discord can skip an event, and then ``r`` covers a message nobody heard, so the next
    sweep reads from the first of them again and runs what is not among them.

    A base for the state class that owns ``_lock`` and the ``_writer`` persisting ``_seen_snapshot()``. A gap opens
    for every chat when the process starts and on every new Discord session. Stores chat, user and guild ids and
    message ids: no content.
    """

    _MAX_SEEN = 500
    _MAX_HELD = 2000    # ids heard and not finished, over all chats; past it the oldest is forgotten
    _MAX_TAKEN = 20000  # ids this process remembers having heard or run
    _MAX_RANGES = 16    # per chat; past it the oldest unread span is given up
    _MAX_CHECK = 100    # ids per chat in ``l``; past it the oldest is taken as proven
    _CHECK_S = 900.0
    _lock: Any
    _writer: Any
    _state_path: Callable[[], Path]
    flush: Callable[[], bool]

    def _init_seen(self) -> None:
        # Commands that began, the ids of each in a line that ends in a dot, beside the state file. A line is written on the event loop right before
        # the command acts, which the state file is too slow for; it survives a kill, not a power cut.
        self._begun_path = self._state_path().with_suffix(".begun")
        self._begun_lock = threading.Lock()
        self._begun_is_ours = False            # the file holds only what this process began
        self._starting: dict[int, str] = {}    # a command about to act -> the machine's boot when that was written down
        self._acting: dict[int, str] = {}      # message id -> chat: a command that began and is not over
        self._untold: dict[int, str] = {}      # message id -> chat: one a dead process had begun; the chat is not told yet
        self._split_unsaved = False            # what ``split_from_restored`` did is not on disk yet
        self._seen: dict[str, dict[str, Any]] = {}
        self._seen_max = 0   # the newest message id heard in any chat; before any, when Discord first connected
        self._first = 0      # when Discord first connected: nothing from before it is read
        self._floor = 0      # where to read a chat with no entry from; 0 when no gap is open
        self._gap_gen = 0    # counts gap openings, so a sweep can tell that a session began while it ran
        self._known: set[str] = set()         # the chats with an entry when the newest gap opened
        self._held: dict[int, str] = {}       # message id -> chat: heard or run by this process, not finished
        self._taken: OrderedDict[int, bool] = OrderedDict()  # every id this process heard live or ran: a sweep gave it
        self._joined: dict[int, int] = {}     # an unfinished message id -> the id its turn's row carries

    def _load_seen(self, raw: Any, now: float) -> None:
        if not isinstance(raw, dict):
            return
        # An id later than now was stored under a wrong clock: read as now, or nothing is recovered until then.
        limit = snowflake_at(now)
        acted, over = self._may_have_acted(raw.get("starting"))
        cut = raw.get("acting")
        self._untold = {_as_id(mid): str(cid) for mid, cid in (cut.items() if isinstance(cut, dict) else ())
                        if _as_id(mid) and _as_id(mid) not in over}
        chats = raw.get("chats")
        for cid, rec in (chats.items() if isinstance(chats, dict) else ()):
            if not isinstance(rec, dict) or not _as_id(rec.get("c")):
                continue
            entry = _entry(min(_as_id(rec.get("c")), limit))
            entry["r"] = _ranges(rec.get("r"), entry["c"], limit)
            entry["l"] = _heard(rec.get("l"), entry["c"])
            unfinished = rec.get("h")
            unfinished = {_as_id(mid) for mid in (unfinished if isinstance(unfinished, list) else ())} - {0}
            entry["o"] = unfinished - acted
            self._untold.update(dict.fromkeys((unfinished & acted) - over, str(cid)))
            for key in ("u", "gid"):
                if rec.get(key):
                    entry[key] = str(rec[key])
            self._seen[str(cid)] = entry
        joined = raw.get("joined")
        self._joined = {_as_id(mid): _as_id(turn) for mid, turn in (joined.items() if isinstance(joined, dict) else ())
                        if _as_id(mid) and _as_id(turn)}
        self._seen_max = min(_as_id(raw.get("max")), limit)
        self._floor = min(_as_id(raw.get("floor")), limit)
        self._first = min(_as_id(raw.get("first")), limit)
        self._open_gaps_locked()  # the process was away

    def _seen_snapshot(self) -> dict[str, Any]:
        """Caller holds the lock."""
        if not self._seen and not self._seen_max:
            return {}
        chats: dict[str, dict[str, Any]] = {}
        recent = snowflake_at(time.time() - self._CHECK_S)
        for cid, rec in self._seen.items():
            chats[cid] = {key: value for key, value in rec.items() if key not in ("o", "g", "r", "l")}
            if len(rec["l"]) > 1 and rec["c"] > recent:
                chats[cid]["l"] = list(rec["l"])
            if len(rec["r"]) > 1:
                chats[cid]["r"] = [list(pair) for pair in rec["r"]]
            if rec["o"]:
                chats[cid]["h"] = sorted(rec["o"])
        for mid, cid in self._held.items():
            if cid in chats:
                chats[cid]["h"] = sorted({*chats[cid].get("h", ()), mid})
        seen = {"chats": chats, "max": self._seen_max, "floor": self._floor, "first": self._first}
        open_ids = {mid for rec in chats.values() for mid in rec.get("h", ())}
        if joined := {str(mid): turn for mid, turn in self._joined.items() if mid in open_ids}:
            seen["joined"] = joined
        if starting := {str(mid): boot for mid, boot in self._starting.items() if mid in open_ids}:
            seen["starting"] = starting
        if acting := {str(mid): cid for mid, cid in {**self._untold, **self._acting}.items()}:
            seen["acting"] = acting
        return {"seen": seen}

    def _may_have_acted(self, starting: Any) -> tuple[set[int], set[int]]:
        """Of the commands a dead process was about to run, those that are not run again: each that began, and each
        written down before the machine last started, which can have lost the line that says so. A line without its dot
        is of an append that failed, and that command did not run. Second: the commands that were over."""
        starting = starting if isinstance(starting, dict) else {}
        try:
            lines = self._begun_path.read_text(encoding="utf-8-sig").splitlines()
        except FileNotFoundError:
            lines = []
        except OSError:
            return {_as_id(mid) for mid in starting}, set()  # cannot tell: never twice
        begun, over = ({_as_id(mid) for line in lines if line.endswith(end) for mid in line.split()[:-1]}
                       for end in (" .", " !"))
        now = machine_boot()  # "" where a boot has no name (Windows): that proves nothing, so never twice
        return {_as_id(mid) for mid, boot in starting.items() if _as_id(mid) in begun or not now or boot != now}, over

    def command_about_to_start(self, message_ids: Iterable[Any]) -> bool:
        """Write down that these commands begin next, still unfinished until ``command_begins``. False when it could
        not be written. BLOCKING, as ``flush`` is."""
        ids, boot = self.unfinished_of(message_ids), machine_boot()
        with self._lock:
            self._starting.update(dict.fromkeys(ids, boot))
        if not self.flush():
            return False
        with self._begun_lock:
            if not self._begun_is_ours:  # the state just written settles what an earlier process began
                self._begun_path.write_bytes(b"")
                self._begun_is_ours = True
        return True

    def command_begins(self, message_ids: Iterable[Any]) -> None:
        """These commands act now: no later start runs them. One short append, so it runs on the event loop: between
        it and the command no other task gets a turn."""
        with open(self._begun_path, "a", encoding="utf-8") as file:
            file.write(f"\n{' '.join(str(_as_id(mid)) for mid in message_ids)} .")  # the line before may be cut short
        with self._lock:
            for mid in map(_as_id, message_ids):
                chat = self._held.get(mid) or next((cid for cid, rec in self._seen.items() if mid in rec["o"]), None)
                if chat:
                    self._acting[mid] = chat
        self.settled(message_ids)

    def command_over(self, message_ids: Iterable[Any]) -> None:
        """These commands ran to their end: the next start has nothing to tell their chats."""
        ids = [mid for mid in map(_as_id, message_ids) if self._acting.pop(mid, None)]
        if not ids:
            return
        try:
            with open(self._begun_path, "a", encoding="utf-8") as file:
                file.write(f"\n{' '.join(map(str, ids))} !")
        except OSError:
            logger.debug("could not note that a command is over", exc_info=True)  # the next write of the state says it

    def untold(self) -> dict[int, str]:
        """The commands that had begun when an earlier process died, each with its chat."""
        with self._lock:
            return dict(self._untold)

    def told(self, message_id: int, *, failed_in: str | None = None) -> None:
        """Its chat is told; *failed_in* that chat: it was not after all."""
        with self._lock:
            if failed_in:
                self._untold[message_id] = failed_in
            else:
                self._untold.pop(message_id, None)
        self._writer.schedule()

    def _open_gaps_locked(self) -> None:
        self._gap_gen += 1
        self._known = set(self._seen)
        for rec in self._seen.values():
            rec["g"] = True
        if not self._floor and self._seen_max:
            self._floor = max(self._seen_max, self._first)

    def _bound_seen_locked(self) -> None:
        over = len(self._seen) - self._MAX_SEEN
        if over <= 0:
            return

        # A chat with something unread or unfinished is kept before a settled one; among equals the one heard
        # longest ago goes.
        def rank(item: tuple[str, dict[str, Any]]) -> tuple[bool, int]:
            return bool(item[1]["g"] or item[1]["o"] or len(item[1]["r"]) > 1), item[1]["c"]
        for cid, _rec in sorted(self._seen.items(), key=rank)[:over]:
            del self._seen[cid]

    def _cover_locked(self, rec: dict[str, Any], first: int, last: int) -> None:
        """Ids ``first`` to ``last`` are heard or read."""
        if first > last:
            return
        ranges: list[list[int]] = []
        for pair in sorted([*rec["r"], [first, last]]):
            if ranges and pair[0] <= ranges[-1][1]:
                ranges[-1][1] = max(ranges[-1][1], pair[1])
            else:
                ranges.append(list(pair))
        if len(ranges) > self._MAX_RANGES:
            logger.warning("restart recovery: more than %d unread spans in one chat; the oldest is given up",
                           self._MAX_RANGES - 1)
            ranges[:2] = [[ranges[0][0], ranges[1][1]]]
        rec["r"], rec["c"] = ranges, ranges[-1][1]

    def _heard_locked(self, rec: dict[str, Any], mid: int) -> None:
        """``mid`` was heard live or run by a sweep: what lies between it and its neighbours in ``l`` is not proven
        read. The list begins at the newest id heard before it; what is older than its first is proven."""
        ids = rec["l"] = rec["l"] or [rec["c"]]
        if mid > ids[0] and mid not in ids:
            ids.append(mid)
            ids.sort()
        oldest = ids[-1] - (int(self._CHECK_S * 1000) << 22)
        while len(ids) > 1 and (ids[1] <= oldest or len(ids) > self._MAX_CHECK):
            del ids[0]

    def _named_locked(self, rec: dict[str, Any], dm_user: Any, guild_id: Any) -> None:
        if dm_user:
            rec["u"] = str(dm_user)
        if guild_id:
            rec["gid"] = str(guild_id)

    def adopt(self, earlier: "SeenChatsState") -> None:
        """``earlier`` belonged to the adapter instance this one replaces in the same process (the gateway builds
        a new one to reconnect): what that one heard, ran and still holds is not unfinished work of a dead process."""
        with earlier._lock:
            taken, held = dict(earlier._taken), dict(earlier._held)
        with self._lock:
            self._taken.update(taken)
            self._held.update(held)
            self._acting = earlier._acting  # shared: the command that runs now ends in the earlier one
            self._untold = {mid: cid for mid, cid in self._untold.items() if mid not in taken}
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

    def note_message(self, message: Any) -> bool:
        """Record a message Discord delivered, before any gate, as not finished until ``settled``.
        True when this process now holds it and did not before. Loop-safe; never raises into the inbound path."""
        try:
            dm_user, guild_id = _who(message)
            return self.note_seen(message.channel.id, message.id, dm_user=dm_user, guild_id=guild_id, hold=True)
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
                rec = self._seen[cid] = _entry(self._floor, tail=True) if self._floor else _entry(mid)
            self._heard_locked(rec, mid)
            if mid > rec["c"]:
                # The first message heard since a gap opened leaves what lies before it unread; from it on this
                # session hears the chat.
                self._cover_locked(rec, mid if rec["g"] else rec["c"], mid)
                rec["g"] = False
            self._named_locked(rec, dm_user, guild_id)
            self._seen_max = max(self._seen_max, mid)
            held = hold and mid not in self._taken
            self._take_locked(cid, mid, hold=held)
            self._bound_seen_locked()
        self._writer.schedule()
        return held

    def note_dm_user(self, channel_id: Any, dm_user: Any) -> None:
        """The chat's entry learns whose DM it is, so no sweep opens that person's DM to find it."""
        with self._lock:
            rec = self._seen.get(str(channel_id))
            if rec is not None:
                self._named_locked(rec, dm_user, None)
        self._writer.schedule()

    def _take_locked(self, cid: str, mid: int, *, hold: bool, swept: bool = False) -> None:
        self._taken[mid] = swept or self._taken.get(mid, False)
        while len(self._taken) > self._MAX_TAKEN:
            self._taken.popitem(last=False)
        self._joined.pop(mid, None)  # it runs by itself now
        if swept:  # its row will not hold what was joined to it
            self._joined = {other: turn for other, turn in self._joined.items() if turn != mid}
        rec = self._seen.get(cid)
        if rec is not None:
            rec["o"].discard(mid)
            self._heard_locked(rec, mid)
        if hold:
            self._held[mid] = cid
            while len(self._held) > self._MAX_HELD:
                del self._held[min(self._held)]

    def read(self, channel_id: Any, after: int, through: int, *, dm_user: Any = None, guild_id: Any = None) -> None:
        """A sweep read the chat from ``after`` up to and with ``through``: no later read goes over that again,
        whatever becomes of this sweep."""
        cid = str(channel_id)
        with self._lock:
            rec = self._seen.get(cid)
            if rec is None:
                rec = self._seen[cid] = _entry(after, tail=True)
            self._cover_locked(rec, after, through)
            self._named_locked(rec, dm_user, guild_id)
            self._bound_seen_locked()
        self._writer.schedule()

    def note_read(self, message: Any, after: int = 0) -> None:
        """A sweep that read the chat from ``after`` is about to run this command: the chat is read up to it,
        whatever the command does. With no ``after`` only the command itself is; and one up to the newest message
        heard changes nothing there, or what lies between the two would count as unread and run again."""
        mid = int(message.id)
        dm_user, guild_id = _who(message)
        with self._lock:
            rec = self._seen.get(str(message.channel.id))
            known = not after and rec is not None and mid <= rec["c"]
        if not known:
            self.read(message.channel.id, after or mid, mid, dm_user=dm_user, guild_id=guild_id)
        self.take(message.channel.id, mid)

    def take(self, channel_id: Any, message_id: Any) -> bool:
        """A sweep is about to run this message: this process holds it from now on. True when others were joined to it:
        the caller writes to disk that they no longer are before its row can exist, or a later start takes that row
        for theirs."""
        mid = _as_id(message_id)
        with self._lock:
            had_joined = mid in self._joined.values()
            self._take_locked(str(channel_id), mid, hold=True, swept=True)
        self._writer.schedule()
        return had_joined

    def swept(self, message_ids: Iterable[Any]) -> dict[int, str]:
        """Those of ``message_ids`` that a sweep of this process gave and that are not finished, each with its chat."""
        with self._lock:
            return {mid: self._held[mid] for mid in map(_as_id, message_ids)
                    if mid in self._held and self._taken.get(mid)}

    def taken(self, message_id: Any) -> bool:
        """This process heard the message live or ran it: no sweep of this process gives it again."""
        with self._lock:
            return _as_id(message_id) in self._taken

    def unfinished_of(self, message_ids: Iterable[Any]) -> list[int]:
        """Those of ``message_ids`` that are heard and not finished."""
        ids = {_as_id(mid) for mid in message_ids} - {0}
        with self._lock:
            return sorted(mid for mid in ids
                          if mid in self._held or any(mid in rec["o"] for rec in self._seen.values()))

    def held_in(self, channel_ids: Iterable[Any]) -> list[int]:
        """The messages this process heard or ran in these chats and has not finished."""
        chats = {str(cid) for cid in channel_ids if cid}
        with self._lock:
            return sorted(mid for mid, cid in self._held.items() if cid in chats)

    def joined(self, turn_id: Any, message_ids: Iterable[Any]) -> bool:
        """These unfinished messages run as one turn whose transcript row will carry ``turn_id`` only. True when
        that is news: the caller writes it to disk before the row can exist."""
        turn, new = _as_id(turn_id), False
        for mid in self.unfinished_of(message_ids):
            with self._lock:
                if turn and mid != turn and self._joined.get(mid) != turn:
                    self._joined[mid], new = turn, True
        return new

    def split_from_restored(self, restored: Callable[[int], bool]) -> bool:
        """A turn restored from the gateway's files holds the messages its file names, and ``restored`` says so of each.
        One that an earlier process joined to it after the file was written is not in it: it runs by itself. True until
        that is on disk (``split_saved``): the caller writes it before the turn's row can exist."""
        with self._lock:
            left = [mid for mid, turn in self._joined.items()
                    if mid not in self._taken and restored(turn) and not restored(mid)]
            for mid in left:
                del self._joined[mid]
            self._split_unsaved = self._split_unsaved or bool(left)
            return self._split_unsaved

    def split_saved(self) -> None:
        with self._lock:
            self._split_unsaved = False

    def joined_into(self, message_ids: Iterable[Any]) -> list[int]:
        """The unfinished messages that were joined into the turns of these."""
        ids = {_as_id(mid) for mid in message_ids} - {0}
        with self._lock:
            return [mid for mid, turn in self._joined.items() if turn in ids]

    def turn_of(self, message_id: Any) -> int:
        """The id of the turn's row an unfinished message was joined into; 0 when it ran by itself."""
        with self._lock:
            return self._joined.get(_as_id(message_id), 0)

    def settled(self, message_ids: Iterable[Any]) -> bool:
        """These messages are finished (a transcript row, an answer intake consumed, a gate's refusal): no later
        start runs them. True when one of them was open."""
        ids = {_as_id(mid) for mid in message_ids} - {0}
        with self._lock:
            found = False
            for mid in ids:
                self._starting.pop(mid, None)
                found = self._held.pop(mid, None) is not None or found
                self._joined.pop(mid, None)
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
        """``(generation, floor, chats with something unread or unfinished)``, the chat heard most recently first.
        A chat's ``holes`` are its unread spans in order, each ``(after, up to)``; up to 0 is to the present. Its
        ``l`` are the ids heard one by one, when there is something between them to check."""
        with self._lock:
            chats = []
            for cid, rec in self._seen.items():
                ranges = rec["r"]
                holes = [(ranges[n][1], ranges[n + 1][0]) for n in range(len(ranges) - 1)]
                if rec["g"]:
                    holes.append((rec["c"], 0))
                if holes or rec["o"]:
                    check = list(rec["l"]) if len(rec["l"]) > 1 else []
                    chats.append((cid, {**rec, "o": set(rec["o"]), "holes": holes, "l": check}))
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

    def read_to_present(self, channel_id: Any, generation: int, after: int = 0, *, through: int = 0,
                        dm_user: Any = None, guild_id: Any = None) -> None:
        """A sweep read the chat from ``after`` to the present; or, with no ``after``, found that the chat holds
        nothing unread. A session that began after the sweep took ``generation`` keeps what follows unread.
        ``through`` is the last message the read gave: one skipped between two heard after it is still to find."""
        cid = str(channel_id)
        with self._lock:
            rec = self._seen.get(cid)
            if rec is None:
                if not after:
                    return
                rec = self._seen[cid] = _entry(after, tail=True)
            if generation == self._gap_gen:
                # To the present, in the session that is still on: it hears whatever comes from here.
                self._cover_locked(rec, after or rec["r"][0][0], rec["c"])
                rec["g"] = False
                if through:
                    rec["l"] = [through, *(mid for mid in rec["l"] if mid > through)]
            elif not after:
                rec["r"] = [[rec["c"], rec["c"]]]
            self._named_locked(rec, dm_user, guild_id)
            self._bound_seen_locked()
        self._writer.schedule()

    def close_floor(self, generation: int) -> None:
        """Every chat without an entry was looked at since the gap opened."""
        with self._lock:
            if generation != self._gap_gen:
                return
            self._floor = 0
        self._writer.schedule()
