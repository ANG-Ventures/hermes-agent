"""Which session host has which chat: the holder's side (fabric spec v2.1, sections 4.3 and 4.6; card t_f9d70212).

A chat belongs to at most one session host, and the proof is the session's signed lease grant. Everything here
rides the relay contract as it is: a host's calls are ``outbound`` actions, the holder's word is in their result.

A chat is its platform, the session's key and the chat id: ``scope_id`` in a hold is the SESSION KEY, not the guild.
Each user of a channel can be a session of their own, on a computer of its own. An event's key is the one its adapter
derived (``InboundEvent.session_key``), which is the gateway's for the same settings.

**Hold** (``{"op": "fabric_hold", "holds": [{"grant", "chat": {"scope_id", "chat_id"} or null}], "release":
[grant]}``, sent by a host every few seconds for the sessions that may work). Each grant is checked against the
keyring. The result is ``{"success": true, "word": "nothing" | "coordinator_unreachable", "held": {session_id: ""
or why not}}``.

* The holder keeps the highest epoch it has seen per session. A grant below it is refused: the session moved.
* A higher epoch takes the session, and its chat, from the computer that had it. A grant that takes or begins a
  session must not have run out; the computer that already holds one may keep showing it (frozen, below).
* A chat that another computer's session holds is refused to a different session. That computer ``release``s it
  when the session's loop has ended; one this holder has not heard for that session for ``STOP_AFTER_S`` (the quiet
  the coordinator asks before it grants elsewhere) went down without a release, and no longer keeps the chat. Once another computer has taken it, the
  silent one's session sends no frame until a hold of it gets a chat again, under whatever grant it shows next.
* The same holds for every session that had a chat and has it no more: one whose chat another session took, also
  on the same computer, and one that released while it had the chat. The mark and the session's epoch outlive the
  release: a grant below the epoch it released at is refused (the checked model: skill ``verify-session-placement``).

**Frames.** Every other action but a read carries ``frame_header`` (the contract's shape: session, epoch, key). A
header below the session's epoch, from another computer, or for a session that showed no grant is refused and
logged, so a stale computer cannot speak. A ``send``, ``send_media`` or ``prompt`` whose key was already sent is
answered with the first one's result and not sent again.

**Inbound.** ``take`` is the adapter's sink. An event is buffered, then written to its chat's host with its
``bufferId``; ``inbound_ack`` forgets it. A host that dials again gets what it has not acknowledged, in order.

**A message its host cannot take.** With *dead_letter*, a host's ``{"type": "inbound_failed", "bufferId", "error"}``
is one failed offer of that entry, kept in the buffer's file and logged with its chat. It counts only on the link
the entry was last written to, and once for each offer: a report that arrives after its link went says nothing of
the offer made since. The entry is offered again on the host's next link, and on the same link after
``OFFER_AGAIN_S`` (a link that stays up for days would otherwise hold it for days); the chat's later messages
overtake it. It is handed to *dead_letter* and then forgotten (offered no more, and never acknowledged by anyone)
at a failed offer that leaves all three true:

* ``MAX_OFFERS`` offers of it have failed;
* the first and the last of them lie ``SET_DOWN_SPAN_S`` or more apart;
* the host has acknowledged another message since the first of them.

So one outage, however many links it drops, sets nothing down: its failures lie close together, or the host took
nothing meanwhile. Until then the entry is held. A link that ends with no word of an entry is no failed offer of it:
a host that restarts five times must not cost the chats what they wait for.

**The coordinator.** ``check_coordinator`` asks the injected probe. While it fails, every hold is answered
``coordinator_unreachable`` ("keep what you have"), and a chat with no session gets ``COORDINATOR_DOWN_LINE`` once.

**Quiet.** ``POST /fabric/quiet {"v": 1, "session_id", "host"}`` with a door-call credential (``wire.sign_call``,
call name ``holder_quiet``) answers ``{"v": 1, "session_id", "host", "quiet_s"}``: how long since this holder last
heard that computer for that session, in a hold or a frame. A computer it never heard counts from the holder's
start. The coordinator grants a chat to another computer only with 45 s of it (``holder_quiet_s``), so a computer
that keeps answering through its holder keeps its chat. The clock counts the time the holder's computer sleeps.

**Home.** With *home*, the computer of that name gets every chat no session holds, and may speak without a frame header
in every chat another computer does not hold: a gateway that runs the bot's sessions itself, with no lease. Without
it, a chat no session holds waits for a hold. ``DiscordHolder`` gives a home and no keys, so there no other computer
can hold a chat.

Who holds what is kept in the buffer's file, so a holder that restarts still knows it: a chat that was held is not the
home's, nor another computer's, while its own computer has yet to dial again. That computer counts as quiet from the
holder's start. Kept with it, in the same write: which sessions had a chat and have it no more, and the epoch each
released session let go at, so the next holder still refuses that session's frame and a grant below that epoch. The
grant a session showed is kept with it too: one the keyring no longer accepts after the restart (its key taken out or
replaced) keeps the chat from everyone else, and its computer gets no message and sends no frame until it shows a
grant that verifies. With a buffer in memory a restart forgets, and the holder hears each host's next hold. The
holder's own lease and its move are FAB-H4.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from aiohttp import web

from fabric.contracts import wire
from fabric.lease.client import STOP_AFTER_S
from fabric.lease.clock import sleep_counting_clock

from .buffer import Buffer, Chat, Entry
from .core.contract import FrameTooLarge, encode_frame
from .core.server import ConnectorServer, Frame, Link, OutboundHandler

logger = logging.getLogger(__name__)

HOLD_OP = "fabric_hold"
QUIET_CALL, QUIET_PATH = "holder_quiet", "/fabric/quiet"
#: The values of ``fabric.lease.HolderWord`` a holder can say; a host works out LOST itself.
WORD_NOTHING, WORD_UNREACHABLE = "nothing", "coordinator_unreachable"
#: A refused frame's ``code``. Not the egress decline: the chat is fine, this session may not speak.
FENCED = "fenced"
COORDINATOR_DOWN_LINE = "The coordinator is down. Conversations already running continue; this one waits."
TOO_LARGE_LINE = "That message is too large to hand on (over 1 MiB with its context), so it was not read. " \
                 "Please send it in parts, or as a file."
DROPPED_LINE = "Too many messages were waiting here, and an earlier one of this chat was dropped unread. " \
               "Please send it again."
NOT_KEPT_LINE = "That message could not be written down here (the file was busy for a minute), so it was not " \
                "read. Please send it again."
SET_DOWN_LINE = "A message of yours here could not be run, and will not be tried again. Please send it again."
#: Actions that change nothing on the platform and so need no frame header.
READ_ONLY_OPS = frozenset({"get_chat_info"})
#: Actions that post a new message: a repeat of one is dropped by its key.
KEYED_OPS = frozenset({"send", "send_media", "prompt"})
#: Keys remembered for the repeat check, oldest dropped first.
MAX_KEYS = 4096
#: How long ``take`` goes on trying to write a message its file refuses (locked by a backup or an open shell, busy,
#: a full disk): each try waits ``KEEP_TRY_S`` for the file, ``KEEP_AGAIN_S`` apart. Then the sender is told.
KEEP_WAIT_S, KEEP_TRY_S, KEEP_AGAIN_S = 60.0, 0.2, 0.5
#: Failed offers of one message before it can be set down and offered no more.
MAX_OFFERS = 5
#: The least time from the first of them to the last: five failures inside it are one outage's.
SET_DOWN_SPAN_S = 600.0
#: How long after a failed offer the entry is offered again on the same link: after the first failure, the second,
#: and so on; the last value for every later one. With these the sixth failure on a link that stays up comes
#: 750 s after the first, past ``SET_DOWN_SPAN_S``.
OFFER_AGAIN_S = (30.0, 60.0, 120.0, 240.0, 300.0)


def chat_of(platform: str, where: Mapping[str, Any]) -> Chat:
    return platform, str(where.get("scope_id") or ""), str(where["chat_id"])


@dataclass
class _Held:
    host: str
    epoch: int
    chat: Optional[Chat]
    key_id: str = ""  # of the grant kept with the row; a grant under another key is written again
    # Restored from the file, and the grant kept with it does not verify under the keyring now (its key was taken
    # out or replaced): the chat stays this session's, so nobody else gets it, but its computer gets no message
    # and sends no frame until it shows a grant that does verify.
    unproven: bool = False
    grant: Any = field(default=None, compare=False)


class ChatOwnership:
    """Plugs into *server*. *send* carries out an allowed outbound frame on the platform; *say* posts one line
    in the chat an inbound event came from, and answers whether it is posted; *coordinator_up* answers whether the
    coordinator can be reached."""

    def __init__(self, server: ConnectorServer, keys: Mapping[str, bytes], send: OutboundHandler, *,
                 say: Callable[[Mapping[str, Any], str], Awaitable[Optional[bool]]],
                 coordinator_up: Callable[[], Awaitable[bool]], home: str = "", buffer: Optional[Buffer] = None,
                 dead_letter: Optional[Callable[[Entry], None]] = None,
                 clock: Optional[Callable[[], float]] = None,
                 wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 offer_again_s: Sequence[float] = OFFER_AGAIN_S) -> None:
        self._server, self._keys, self._send, self._say = server, keys, send, say
        self._coordinator_up, self._clock, self._wall_ms = coordinator_up, clock or sleep_counting_clock(), wall_ms
        self.buffer, self._home, self._dead_letter = buffer or Buffer(), home, dead_letter
        self.coordinator_reachable = True
        self._started = self._clock()
        self._sessions: dict[str, _Held] = {}
        self._lost: set[str] = set()  # sessions that had a chat and have it no more: no frame until they hold one
        self._floor: dict[str, int] = {}  # session id -> the epoch it released at: an older grant does not return
        self._owners: dict[Chat, str] = {}  # chat -> session id
        self._heard: dict[tuple[str, str], float] = {}  # (session id, host) -> when
        self._told: set[Chat] = set()
        self._took: dict[str, float] = {}  # host -> when (wall clock, s) it last acknowledged a message
        self._idle: set[str] = set()
        self._draining: dict[str, asyncio.Lock] = {}
        self._keeping = asyncio.Lock()  # one message is written at a time, in the order they came
        self._sent: OrderedDict[str, asyncio.Future[dict[str, Any]]] = OrderedDict()
        self._offer_again_s = tuple(offer_again_s)
        self._again: dict[str, tuple[Link, asyncio.Future[Any]]] = {}  # buffer id -> the wait, on its link, before its next offer
        for session_id, held_host, epoch, chat, lost_chat, grant in self.buffer.held():  # what the holder before knew
            if lost_chat:
                self._lost.add(session_id)
            if held_host is None:
                self._floor[session_id] = epoch
                continue
            unproven = bool(wire.verify_grant(grant, keys))
            if unproven:
                logger.warning("connector: session %s of %s was held under a grant the keyring no longer accepts: "
                               "its chat is kept for it, and it gets and sends nothing until it shows a grant "
                               "that verifies", session_id, held_host)
            key_id = grant.get("key_id", "") if isinstance(grant, dict) else ""
            self._sessions[session_id] = _Held(held_host, epoch, chat, str(key_id), unproven, grant)
            if chat is not None:
                self._owners[chat] = session_id
        server.outbound = self._outbound
        server.on_link_ready = self._on_link_ready
        server.handlers.update(inbound_ack=self._on_ack, going_idle=self._on_going_idle, inbound_failed=self._on_failed)
        server.app.router.add_post(QUIET_PATH, self._quiet)

    # -- the coordinator ----------------------------------------------------------------------------------------------
    async def check_coordinator(self) -> bool:
        """Ask the probe; call it every few seconds. No answer is "unreachable"."""
        try:
            reachable = bool(await self._coordinator_up())
        except OSError:
            reachable = False
        if reachable and not self.coordinator_reachable:
            self._told.clear()
        self.coordinator_reachable = reachable
        return reachable

    # -- who holds what -----------------------------------------------------------------------------------------------
    def owner(self, chat: Chat) -> Optional[str]:
        """The computer whose session holds *chat*, else the home."""
        session_id = self._owners.get(chat)
        return self._sessions[session_id].host if session_id is not None else self._home or None

    def _unproven(self, chat: Chat) -> bool:
        session_id = self._owners.get(chat)
        return session_id is not None and self._sessions[session_id].unproven

    def quiet_s(self, session_id: str, host: Optional[str] = None) -> float:
        """How long since *host* was heard for the session; with no *host*, since any computer was."""
        heard = [at for (session, far), at in self._heard.items() if session == session_id and host in (None, far)]
        return self._clock() - max(heard, default=self._started)

    def _claim(self, host: str, platform: str, hold: Any) -> str:
        """Take one hold of *host*. "" when it holds the session (and the chat), else why not."""
        hold = hold if isinstance(hold, dict) else {}
        grant: Any = hold.get("grant")
        if "chat" not in hold:  # taken as "no chat", it would leave the chat's messages here with nobody told
            return "chat: name the session's chat, or null for a session in none"
        where: Any = hold["chat"]
        errors = wire.verify_grant(grant, self._keys)
        if errors:
            return "grant refused: " + "; ".join(errors[:3])
        session_id, epoch = grant["session_id"], grant["epoch"]
        known = self._sessions.get(session_id)
        if grant["host"] != host:
            return f"the grant is for {grant['host']}"
        floor = known.epoch if known is not None else self._floor.get(session_id, 0)
        if epoch < floor or (known is not None and epoch == known.epoch and known.host != host):
            return f"moved: the session is held at epoch {floor}"
        if (known is None or epoch > known.epoch) and grant["expires_at_ms"] + wire.CALL_FRESH_MS < self._wall_ms():
            return "the grant ran out: renew it first"
        try:
            chat = chat_of(platform, where) if where is not None else known.chat if known is not None else None
        except (AttributeError, KeyError):
            return "chat: must be {scope_id, chat_id} or null"
        held_by = self._owners.get(chat) if chat is not None else None
        rows: list[tuple[str, Optional[str], int, Optional[Chat], bool, Any]] = []
        if held_by not in (None, session_id):
            taken = self._sessions[held_by]
            if taken.host != host and self.quiet_s(held_by, taken.host) < STOP_AFTER_S:
                return f"the chat is {taken.host}'s"
            # This computer's earlier session in the chat, or a silent computer's. A frame it sent before it
            # stopped can still arrive, under the grant it showed: it does not go out into this chat.
            rows.append((held_by, taken.host, taken.epoch, None, True, taken.grant))
        # The mark outlives a newer grant, a move and a release: only a chat of its own lifts it.
        lost = chat is None and session_id in self._lost
        now = _Held(host, epoch, chat, grant["key_id"], grant=grant)
        if known != now or lost != (session_id in self._lost):  # mostly a hold says what is known
            rows.append((session_id, host, epoch, chat, lost, grant))
        # The file first, and a takeover's two rows together: a holder that stops here, or a write that fails,
        # leaves the chat with the session that had it, in the file and in memory alike.
        if rows:
            self.buffer.note_held(*rows)
        if held_by not in (None, session_id):
            self._sessions[held_by].chat = None
            self._lost.add(held_by)
        if known is not None and known.chat not in (None, chat):
            del self._owners[known.chat]
        self._sessions[session_id] = now
        if chat is not None:
            self._owners[chat] = session_id
            self._lost.discard(session_id)
        self._heard[(session_id, host)] = self._clock()
        return ""

    def _release(self, host: str, grant: Any) -> None:
        held = self._sessions.get(grant["session_id"]) if not wire.verify_grant(grant, self._keys) else None
        if held is None or (held.host, held.epoch) != (host, grant["epoch"]) or grant["host"] != host:
            return
        # The file first: a write that fails leaves the session held. The epoch it lets go at and its mark are
        # in the one row that takes the place of the hold.
        self.buffer.note_held((grant["session_id"], None, held.epoch, None,
                               held.chat is not None or grant["session_id"] in self._lost, None))
        del self._sessions[grant["session_id"]]
        self._floor[grant["session_id"]] = held.epoch
        self._heard.pop((grant["session_id"], host), None)
        if held.chat is not None:
            del self._owners[held.chat]
            self._lost.add(grant["session_id"])

    async def _hold(self, link: Link, action: Mapping[str, Any], platform: str) -> dict[str, Any]:
        held: dict[str, str] = {}
        # A write the file refuses is one hold's or one release's: the rest of the call is still heard. That hold
        # gets no answer, so a turn that is starting fails on it and the host's next round shows it again.
        for grant in action.get("release") or ():
            try:
                self._release(link.gateway_id, grant)
            except sqlite3.Error:
                logger.error("connector: a release by %s was not written, its session stays held",
                             link.gateway_id, exc_info=True)
        for hold in action.get("holds") or ():
            try:
                refusal = self._claim(link.gateway_id, platform, hold)
            except sqlite3.Error:
                logger.error("connector: a hold by %s was not written and gets no answer", link.gateway_id,
                             exc_info=True)
                continue
            grant = hold.get("grant") if isinstance(hold, dict) else None
            session_id = grant.get("session_id") if isinstance(grant, dict) else None
            if refusal:
                logger.warning("connector: hold of %s for chat %s by %s refused: %s", session_id,
                               hold.get("chat") if isinstance(hold, dict) else None, link.gateway_id, refusal)
            if isinstance(session_id, str):
                held[session_id] = refusal
        await self._drain(link.gateway_id)
        return {"success": True, "held": held,
                "word": WORD_NOTHING if self.coordinator_reachable else WORD_UNREACHABLE}

    # -- outbound: the epoch check and the key ------------------------------------------------------------------------
    def _fence(self, host: str, header: Any) -> str:
        """Why a frame with *header* from *host* may not pass; "" when it may."""
        if wire.validate("frame_header", header):
            return "no frame header"
        held = self._sessions.get(header["session_id"])
        if held is None:
            return "the session showed no grant here"
        if header["epoch"] < held.epoch:
            return f"stale epoch {header['epoch']}: the session is held at epoch {held.epoch}"
        if header["epoch"] > held.epoch or held.host != host:
            return "not the grant this session showed"
        if held.unproven:
            return "the keyring here no longer accepts the grant this session showed: hold it again first"
        if header["session_id"] in self._lost:
            return "the session had a chat and has it no more: hold it again first"
        self._heard[(header["session_id"], host)] = self._clock()
        return ""

    def _is_homes(self, link: Link, platform: str, action: Mapping[str, Any]) -> bool:
        """A frame of the home gateway's own, into a chat no other computer holds. It does not name
        its session, so a hold of any session in the chat id refuses it."""
        if link.gateway_id != self._home or "frame_header" in action:
            return False
        ids = {str(action.get("chat_id")), str((action.get("metadata") or {}).get("thread_id"))}
        # A session of the home computer itself whose kept grant no longer verifies keeps its chat from
        # everyone, the home's headerless frame included, until it shows a grant that does.
        return not any(chat[0] == platform and chat[2] in ids and (self.owner(chat) != self._home or self._unproven(chat))
                       for chat in self._owners)

    async def _outbound(self, link: Link, frame: Frame) -> dict[str, Any]:
        action = frame.get("action")
        if not isinstance(action, dict):
            action = {}
        op: Any = action.get("op")
        header: Any = action.get("frame_header")
        platform = str(frame.get("platform") or next(iter(link.fronts), ""))
        if op == HOLD_OP:
            return await self._hold(link, action, platform)
        if op in READ_ONLY_OPS or self._is_homes(link, platform, action):
            return await self._send(link, frame)
        refusal = self._fence(link.gateway_id, header)
        if refusal:
            logger.warning("connector: %s frame from %s refused: %s", op, link.gateway_id, refusal)
            return {"success": False, "error": refusal, "code": FENCED}
        frame = dict(frame, action={name: value for name, value in action.items() if name != "frame_header"})
        if op not in KEYED_OPS:
            return await self._send(link, frame)
        first = self._sent.get(header["key"])
        if first is not None:
            logger.info("connector: %s frame from %s is a repeat of key %s, not sent again", op, link.gateway_id,
                        header["key"][:12])
            return dict(await asyncio.shield(first), repeat=True)
        first = self._sent[header["key"]] = asyncio.ensure_future(self._send(link, frame))
        if len(self._sent) > MAX_KEYS:
            self._sent.popitem(last=False)
        result = await asyncio.shield(first)
        if not result.get("success") and not result.get("ambiguous"):  # it did not land: a retry may send
            self._sent.pop(header["key"], None)
        return result

    # -- inbound: the buffer and its acknowledgements -----------------------------------------------------------------
    async def take(self, inbound: Any) -> None:
        """The sink of an inbound adapter (``DiscordInbound``): *inbound* has the event's ``wire`` form and its
        ``session_key``."""
        event = inbound.wire
        source = event["source"]
        chat = chat_of(source["platform"], {"scope_id": inbound.session_key, "chat_id": source["chat_id"]})
        message_ids = getattr(inbound, "message_ids", ())
        try:
            encode_frame(self._server.inbound_frame(event, "9" * 19))
        except FrameTooLarge as too_large:
            # No link can ever carry it. Said now: kept for the next link, the sender heard nothing for as long
            # as the host was away.
            logger.error("connector: a message in chat %s is dropped: %s", chat, too_large)
            self.buffer.note_taken(message_ids)
            await self._say(event, TOO_LARGE_LINE)
            return
        await self._keep(chat, event, message_ids)
        while self.buffer.dropped:  # the bound dropped the oldest: its chat is told, whoever its host is
            await self._say(self.buffer.dropped.pop(0).event, DROPPED_LINE)
        host = self.owner(chat)
        if host is not None:
            if self._server.link_for(host) is None:
                logger.warning("connector: a message in chat %s is held: %s is not connected (%d held)", chat, host,
                               len(self.buffer.unacked({chat})))
            await self._drain(host)
        elif not self.coordinator_reachable and chat not in self._told:
            await self._say(event, COORDINATOR_DOWN_LINE)
            self._told.add(chat)

    async def _keep(self, chat: Chat, event: Mapping[str, Any], message_ids: Any) -> None:
        """Write *event* to the buffer. A file that refuses the write is tried again for ``KEEP_WAIT_S`` (off the
        event loop between tries, and at least once more); then the sender is told, and the error is raised:
        the message was not taken. Once told to send it again, its sender must not see it run as well: it is
        settled, and the next start does not read it from the chat's history. When the line is not posted, that
        start does."""
        until = self._clock() + KEEP_WAIT_S
        async with self._keeping:  # a later message of the chat is not written before this one
            while True:
                try:
                    self.buffer.add(chat, event, message_ids, busy_s=KEEP_TRY_S)
                    return
                except sqlite3.OperationalError as refused:
                    if self._clock() < until:
                        await asyncio.sleep(KEEP_AGAIN_S)
                        continue
                    logger.error("connector: a message in chat %s was not written in %.0f s (%s): not taken, and "
                                 "its sender is told", chat, KEEP_WAIT_S, refused)
                    if await self._say(event, NOT_KEPT_LINE):
                        self.buffer.note_taken(message_ids)
                    raise

    async def _drain(self, host: str) -> None:
        """Write to *host*'s link, in order, what its chats are owed and this link has not carried."""
        async with self._draining.setdefault(host, asyncio.Lock()):
            link = self._server.link_for(host)
            if link is None or host in self._idle:
                return
            chats = {chat for chat in self.buffer.chats() if self.owner(chat) == host and not self._unproven(chat)}
            for entry in self.buffer.unacked(chats):
                if entry.sent_on is link or self.buffer.get(entry.buffer_id) is not entry:
                    continue
                if self.owner(entry.chat) != host:  # the chat went to another computer during a write
                    continue
                try:
                    written = await self._server.deliver(host, entry.event, entry.buffer_id)
                except FrameTooLarge as too_large:  # no link can ever carry it, and it would hold back the rest
                    logger.error("connector: event %s of %s is dropped: %s", entry.buffer_id, entry.chat, too_large)
                    self.buffer.ack(entry.buffer_id)
                    await self._say(entry.event, TOO_LARGE_LINE)
                    continue
                if not written or self._server.link_for(host) is not link:
                    return  # the link went; the next one drains
                entry.sent_on = link

    async def _on_ack(self, link: Link, frame: Frame) -> None:
        entry = self.buffer.get(str(frame.get("bufferId")))
        if entry is None:
            return
        if self.owner(entry.chat) != link.gateway_id or self._unproven(entry.chat):  # as _drain: it was given none
            logger.warning("connector: %s acknowledged %s, which is not its chat's", link.gateway_id, entry.buffer_id)
            return
        self.buffer.ack(entry.buffer_id)
        self._took[link.gateway_id] = self._wall_ms() / 1000

    async def _on_failed(self, link: Link, frame: Frame) -> None:
        entry, dead_letter = self.buffer.get(str(frame.get("bufferId"))), self._dead_letter
        if dead_letter is None or entry is None:
            return
        if self.owner(entry.chat) != link.gateway_id or self._unproven(entry.chat):  # as _on_ack: it was given none
            return
        if entry.sent_on is not link or entry.failed_on is link:
            # Of an offer on a link that went, or of one already counted. The entry may be with the host again by
            # now, on this link: counted here, that offer would be set down while it runs.
            return
        entry.failed_on = link
        now = self._wall_ms() / 1000
        tries = self.buffer.note_failed(entry.buffer_id, str(frame.get("error") or "")[:300], now, MAX_OFFERS)
        entry.failed += 1
        logger.warning("connector: %s could not take message %s of chat %s (failed offer %d): held, and offered "
                       "again", link.gateway_id, entry.buffer_id, entry.chat, entry.failed)
        if (len(tries) >= MAX_OFFERS and now - tries[0]["at"] >= SET_DOWN_SPAN_S
                and self._took.get(link.gateway_id, float("-inf")) >= tries[0]["at"]):
            # The line first: a write that fails raises, and the entry is still here for its next failed offer,
            # which it gets on this link too (it got none: held without end on a link that stayed up).
            try:
                dead_letter(entry)
            except BaseException:
                self._again_later(entry, link)
                raise
            self.buffer.ack(entry.buffer_id)
            await self._say(entry.event, SET_DOWN_LINE)
            return
        self._again_later(entry, link)

    def _again_later(self, entry: Entry, link: Link) -> None:
        """One next offer of *entry* on *link*. A wait still pending for a link that went is replaced: it would
        end without an offer, and with it in the way this link's failed offer got none."""
        pending = self._again.get(entry.buffer_id)
        if not self._offer_again_s or (pending is not None and pending[0] is link):
            return
        if pending is not None:
            pending[1].cancel()
        wait = self._offer_again_s[min(entry.failed, len(self._offer_again_s)) - 1]
        self._again[entry.buffer_id] = link, self._server.spawn(self._offer_again(entry, link, wait))

    async def _offer_again(self, entry: Entry, link: Link, wait: float) -> None:
        """Offer *entry* once more on *link*, *wait* seconds after its offer there failed. A link that went
        meanwhile needs none: the next one was written the entry as it came."""
        try:
            await asyncio.sleep(wait)
        finally:
            if self._again.get(entry.buffer_id, (None,))[0] is link:  # not the wait that replaced this one
                del self._again[entry.buffer_id]
        if self.buffer.get(entry.buffer_id) is entry and entry.sent_on is link \
                and self._server.link_for(link.gateway_id) is link:
            entry.sent_on = entry.failed_on = None
            await self._drain(link.gateway_id)

    async def _on_going_idle(self, link: Link, _frame: Frame) -> None:
        self._idle.add(link.gateway_id)
        await link.send({"type": "going_idle_ack"})

    async def _on_link_ready(self, link: Link, _platform: str) -> None:
        self._idle.discard(link.gateway_id)
        await self._drain(link.gateway_id)

    # -- the coordinator's question -----------------------------------------------------------------------------------
    async def _quiet(self, request: web.Request) -> web.Response:
        body = await request.read()
        errors = wire.verify_call(request.headers.get(wire.CALL_HEADER), QUIET_CALL, body, self._keys, self._wall_ms())
        if errors:
            return web.json_response({"error": "; ".join(errors)}, status=401)
        try:
            asked = json.loads(body)
            session_id, host = asked["session_id"], asked["host"]
        except (ValueError, TypeError, KeyError):
            return web.json_response({"error": "body: must be {v, session_id, host}"}, status=400)
        if not isinstance(session_id, str) or not isinstance(host, str):
            return web.json_response({"error": "session_id and host must be strings"}, status=400)
        return web.json_response({"v": wire.VERSION, "session_id": session_id, "host": host,
                                  "quiet_s": round(self.quiet_s(session_id, host), 3)})
