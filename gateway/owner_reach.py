"""Reach the owner about a blocking question he has not seen: a text after 15 silent minutes, a call after 30.

Silence is decided on inbound events as they arrive, never from the chat stores: merging, queueing and threading
all happen later and lose what he sent. Any event from the owner on any gateway cancels every open question for good.

Each surface reports from the ONE place all its input passes, ahead of any handler: Discord's raw gateway socket,
Telegram's ``process_update``, Matrix's raw /sync answer. Only platforms with an entry in
``owner_ids`` count: any other (desktop, web, CLI, API server, webhook) neither blocks a send nor cancels one. An
adapter with an entry and no such place keeps ``intake_age`` None: its gateway is "unknown". His iMessages and SMS
reach no gateway: they are read from the host's text store before every text and call (``owner_reach_texts``).

Each gateway is its own process, so each writes a small beat file under ``<root>/state/owner-reach/gateways``:
since when it has listened without a gap, up to when every platform is known to have been read, and the owner's last
event there. A text or call needs every live gateway on this host that runs such a platform to have been read up to
the due time. While one still starts, does not report or has not read that far, it waits, at most ``HOLD_S`` past the due time. A gateway that
restarted or reconnected since the question was asked means "unknown", and so does a clock set back. Unknown means no
text, no call. Known limit: a clock that jumps forward makes a question look older than it is, so its text can go out
early.

The hooks on the intake and turn paths (``_hook``) never raise into their caller; one that fails is a gap.

The text about a chat question carries a short code (Q12), and a text of his that names it is his answer: the host's
reader of his texts hands it to ``owner_reach_answers``. The code stays good when the timers end, until the question itself
is closed.

Questions live in memory only, so a restart forgets them. Off switch: ``<root>/state/owner-reach/OFF``.
Off as well while ``gateway.owner_reach.owner_ids`` in the root config is empty (read at gateway start).

With ``gateway.owner_inbox.reach`` the default profile's gateway also times the blocking asks filed in the approvals
ledger (``<root>/scripts/approvals/approve.py``), each from its filing or, when it was filed before
this process listened, from the moment it did: after a restart an open ask gets a new silent window. Whatever he did, and
any text or call by hand about it (``_names``), since the filing still cancels it. One that was texted
or that something other than an "unknown" ended (his event, a hand call) stays ended. One that a call
read out before its text still gets the text, but no call of its own. The ledger is read on every tick
and says which are open; ``approve.py text`` words and sends the text, and one call reads out every open blocking ask
that is still timed. When he answers that call, ``scripts/wake-agent`` wakes the asking session of each ask it named with
his words and the ``approve.py close`` command (``gateway.owner_inbox.call_wake``). Nothing here closes an ask.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from gateway import owner_reach_answers, owner_reach_texts
from gateway.owner_reach_requests import direct_path, is_automatic, is_automatic_message, is_automatic_path
from utils import atomic_json_write

logger = logging.getLogger(__name__)

TEXT_AFTER_S = 15 * 60
CALL_AFTER_TEXT_S = 15 * 60
TICK_S = 15
BEAT_STALE_S = 120  # also the slack for gateway_state.json, which is re-stamped every 60 s
RETRY_S = 60  # another session texted him inside the door's 10-minute gap, or Echo was on another call
HOLD_S = 15 * 60  # how long past its due time such a text, a call Echo was busy for, or a send held by a ``_NotYet`` may wait
TEXTS_A_DAY = 8  # calls have no cap of their own: each needs its own delivered text
MAX_CHARS = {"text": 400, "call": 300}  # get_attention.py's own limits
DOOR_TIMEOUT_S = {"text": 1000, "call": 1200}  # above get_attention.py's own bounds
# /api/ws reports per request, in tui_gateway/ws.py. The other three carry no key he pressed.
_QUIET_SOCKETS = frozenset({"/api/ws", "/api/pub", "/api/events", "/api/audio/speak-stream"})
_REFUSED = frozenset({2, 3})  # get_attention.py exit codes: nothing was sent
_NOT_NOW = 3  # another session texted him just now, or is texting him
_ECHO_BUSY = 8  # a call only: Echo was on another call, so nothing rang
_APPROVE_REFUSED = frozenset({1, 2, 13})  # approve.py exit codes: nothing was sent
INBOX_READ_CAP_S = 2.0
CHAT_LINK_CAP_S = 10.0
WAKE_CAP_S = 120.0  # ``wake-agent`` only queues a job, which then retries for 20 minutes
_EXPIRED = {"text": " The buttons have expired.", "call": " The buttons have expired: type your answer in the chat."}
_HE_SAID = "HE SAID: "
_ANSWERED = re.compile(r"RESULT: ANSWERED Echo call (\w+)")
_NAMED_ASK = re.compile(r"\b(A\d+): ")  # as ``approve.py blocking-brief`` names each ask it reads out


class _NotYet(str):
    """An unknown that can still clear up by itself: it holds a send back and drops the question only after ``HOLD_S``."""


@dataclass
class _Question:
    key: str
    text: str
    where: str
    link: str
    since: float  # an owner event at or after this cancels
    due: float
    asks: list[dict] = field(default_factory=list)  # what ``text`` was made from, for ``close``
    session_key: str = ""
    texted: bool = False
    busy: bool = False
    expired: bool = False  # its wait timed out, so its buttons do nothing any more
    ask_id: str = ""  # an ask filed in the approvals ledger, not a ``clarify`` question
    ask: dict = field(default_factory=dict)  # that ask as ``approve.py show`` printed it
    called: bool = False  # a call that read out the open asks was placed before this one's text
    unread_lines: list[str] = field(default_factory=list)  # text lines that were not read at the last survey
    clarify_id: str = ""  # the wait that an answer ends, for a question its agent waits for
    origin: dict = field(default_factory=dict)  # the chat that asked, as the control socket's ``wake`` takes it
    code: str = ""  # what he starts a text with to answer it; given when its text goes out
    heard_from: float = 0.0  # every gateway must have listened from here on: ``since``, or later after a restart
    hold_until: float = field(init=False)

    def __post_init__(self) -> None:
        self.heard_from = self.heard_from or self.since
        self.hold_until = self.due + HOLD_S


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.replace('"', "'").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _worded(q: _Question, words: str, kind: str) -> str:
    """What the door is given to say about ``q``. ``q.text`` stays as asked: ``_names`` compares it."""
    note = _EXPIRED[kind] if q.expired else ""
    return _one_line(words or q.text, MAX_CHARS[kind] - len(note)) + note


def _other_link(platform: str, chat_id: str, message_id: Optional[str]) -> str:
    """The web link to a Telegram or Matrix message, ``""`` where there is none: Telegram has one only for a message in
    a supergroup or channel (``-100...``), not in a private chat."""
    if platform == "telegram" and message_id and chat_id.startswith("-100"):
        return f"https://t.me/c/{chat_id[4:]}/{message_id}"
    if platform == "matrix":
        event = f"/{quote(message_id, safe='')}" if message_id else ""
        via = f"?via={chat_id.split(':', 1)[1]}" if ":" in chat_id else ""
        return f"https://matrix.to/#/{quote(chat_id, safe='')}{event}{via}"
    return ""


def _rows(path: Path) -> list[dict]:
    """Rows of a jsonl ledger, ``[]`` when it does not exist yet. A line that does not parse is skipped. In
    our own ledger a send whose row failed is not made; on one in the door's ledger the door itself refuses to send."""
    try:
        lines = path.read_bytes().split(b"\n")
    except FileNotFoundError:
        return []
    rows, torn = [], 0
    for line in lines:
        try:
            rows += [json.loads(line)] if line.strip() else []
        except ValueError:
            torn += 1
    if torn:
        logger.warning("owner reach: skipped %d unfinished row(s) in %s", torn, path)
    return rows


class OwnerReach:
    def __init__(self, root: Path, home: Path, owner_ids: dict[str, frozenset[str]], *,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 inbox: bool = False) -> None:
        self.root, self.owner_ids, self.clock, self.monotonic = root, owner_ids, clock, monotonic
        self.profile = "default" if home == root else home.name
        self.dir = root / "state" / "owner-reach"
        self.ledger = self.dir / "ledger.jsonl"
        self.questions: dict[str, _Question] = {}
        self.coded: dict[str, _Question] = {}  # those with a code that are not closed, also when nothing is timed any more
        self.listening_since: Optional[float] = None
        self.deaf = "just started"  # why it last was not listening
        self.serves = False  # a platform with an owner id has run in this process, or should have
        self.last_event: Optional[dict] = self._event_before_the_start()
        self._clock_offset = clock() - monotonic()
        self._read_until = 0.0
        self._heard_until = 0.0
        self._beat_lock = threading.Lock()
        self._close_lock = threading.Lock()  # ``close`` on the agent thread against the wording of a send
        self._beats = self._beat_written = 0  # a count, so a clock set back cannot hold beats up
        self._event_beat = 0.0
        self._tasks: set[asyncio.Task] = set()
        self.inbox = inbox and self.profile == "default"  # the asks are the host's: one gateway alone reaches him
        self._inbox_seen: set[str] = set()
        self._inbox_down_since: Optional[float] = None  # monotonic: when the asks could first not be read, until they can
        self._inbox_calling = False

    def _event_before_the_start(self) -> Optional[dict]:
        """His last event in the beat of the process before this one, which the first beat of this one replaces."""
        try:
            event = json.loads(self._beat_path(self.profile).read_text(encoding="utf-8-sig"))["owner"]
            return event if event and event["at"] <= self.clock() else None  # later: the clock was set back
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("owner reach: the last beat before the start could not be read", exc_info=True)
            return None

    # ── what happened ───────────────────────────────────────────────────────────────────────────

    def is_owner(self, platform: str, user_id: Any) -> bool:
        return str(user_id) in self.owner_ids.get(platform, ())

    def saw(self, platform: str, kind: str, idle: float = 0.0) -> None:
        """The owner did something, ``idle`` seconds ago."""
        if platform not in self.owner_ids:
            return
        self.serves = True  # also before the first tick: a beat without it tells the other gateways not to wait for us
        self._check_clock()
        now = self.clock()
        at = now - idle
        if self.last_event is None or at >= self.last_event["at"]:
            self.last_event = {"at": at, "platform": platform, "kind": kind}
        cancelled = [q for q in list(self.questions.values())  # the agent thread may have closed one just now
                     if q.since <= at and self.questions.pop(q.key, None)]
        if cancelled or now - self._event_beat >= 1:  # a terminal sends one event per key; the next tick writes the rest
            self._event_beat = now
            self._spawn(self._record_event(cancelled, f"owner event: {platform} {kind} on {self.profile}"))

    def gap(self, why: str) -> None:
        """Events of his may have been lost, or came without a name, up to now."""
        self.listening_since, self.deaf = None, why

    def _check_clock(self) -> None:
        """After the clock was set back, his answer can look older than the question: forget every question."""
        offset = self.clock() - self.monotonic()
        if offset < self._clock_offset - 1:
            self.gap("the clock was set back")
            self._read_until = self._heard_until = 0.0
            dropped = [q for q in list(self.questions.values()) if self.questions.pop(q.key, None)]
            self._spawn(self._record_event(dropped, "unknown: the clock was set back"))
        self._clock_offset = offset

    async def arm(self, key: str, text: str, source: Any, *, since: float, message_id: Optional[str],
                  asks: list[dict], session_key: str, adapter: Any = None, clarify_id: str = "") -> None:
        platform = source.platform.value
        if not self.is_owner(platform, source.user_id):
            await self._log("not_armed", key, why="the turn does not answer the owner")
            return
        chat_link = await self._discord_chat_link(source, adapter) if platform == "discord" else ""
        if self.last_event and self.last_event["at"] >= since:  # after every await: he may have written meanwhile
            await self._log("cancelled", key, why="owner event before the question was posted")
            return
        if since > self.clock():
            await self._log("cancelled", key, why="unknown: the clock was set back")
            return
        name = source.chat_name or source.chat_id
        where, link = f"Chat {name} on {platform.title()}", ""
        if platform != "discord":
            link = _other_link(platform, source.chat_id, message_id)
        elif chat_link:
            link = f"{chat_link}/{message_id}" if message_id else chat_link
            if message_id:  # get_attention.py takes "Discord, ..." only with a link to a message
                where = f"Discord, {name}"
        self.questions[key] = _Question(key, text, where, link, since, self.clock() + TEXT_AFTER_S, asks, session_key,
                                        clarify_id=clarify_id, origin=owner_reach_answers.origin_of(source, self.profile))
        await self._log("asked", key, where=where, link=link)

    @staticmethod
    async def _discord_chat_link(source: Any, adapter: Any) -> str:
        """The thread or channel the question is in. A turn that a wake started has no guild in its source, so then
        the adapter is asked. A link that cannot be found costs the text its link, never the text."""
        chat = source.thread_id or source.prospective_thread_id or source.chat_id
        if source.guild_id:
            return f"https://discord.com/channels/{source.guild_id}/{chat}"
        if adapter is None:
            return ""
        try:
            async with asyncio.timeout(CHAT_LINK_CAP_S):
                return await adapter.chat_link(chat)
        except Exception:  # health: allow BLE001 -- a REST error of any kind; the question must still be timed
            logger.warning("owner reach: no link for chat %s; its text goes out without one", chat, exc_info=True)
            return ""

    def withdraw(self, key: str) -> None:
        """The question is no longer open: see ``Asked.closed``. Runs on the agent thread."""
        with self._close_lock:
            timed, coded = self.questions.pop(key, None), self.coded.pop(key, None)
        self._note_closed(key, timed, coded)

    def _note_closed(self, key: str, timed: Optional[_Question], coded: Optional[_Question]) -> None:
        if timed is not None:
            self._note("cancelled", key, why="the question was closed")
        if coded is not None:
            self._note("code_closed", key, code=coded.code, why="the question was closed")

    def answer_live(self, code: str, answer: str, refs: list[str]) -> bool:
        """End the wait of the question with *code* with *answer*, as it stands. False when no agent waits for it."""
        from approval.clarify_gateway import resolve_gateway_clarify
        with self._close_lock:  # the agent wakes at once and withdraws the question: that must not record it first
            q = next((q for q in self.coded.values() if q.code == code), None)
            if q is None or not q.clarify_id or not resolve_gateway_clarify(q.clarify_id, answer):
                return False
            self.coded.pop(q.key)
            self.questions.pop(q.key, None)
        self._note("code_closed", q.key, code=code, why="answered by text", refs=refs)
        return True

    async def stop_timers(self, code: str) -> None:
        for q in [q for q in list(self.questions.values()) if q.code == code]:
            await self._drop(q, "he answered it by text")

    def close(self, session_key: str) -> None:
        """The agent closed some posted questions of this chat (``_closed``). Runs on the agent thread."""
        closed = []
        with self._close_lock:
            for q in list({**self.coded, **self.questions}.values()):
                if q.session_key != session_key:
                    continue
                q.asks = [ask for ask in q.asks if (session_key, ask.get("ref")) not in _closed]
                if q.asks:
                    q.text = _summary(q.asks)
                else:
                    closed.append((q.key, self.questions.pop(q.key, None), self.coded.pop(q.key, None)))
        for key, timed, coded in closed:
            self._note_closed(key, timed, coded)

    def close_from_before(self, session_key: str) -> None:
        """As ``close``, for the codes that a process before this one gave out. Reads the ledger, on the agent thread."""
        rows = [r for r in _rows(self.ledger) if r.get("code")]
        over = {r["code"] for r in rows if r["event"] == "code_closed"}
        for code, row in {r["code"]: r for r in rows if r["event"] == "would_text"}.items():
            refs = row.get("ask_refs")
            if (refs and code not in over and row["id"] not in self.coded and row["session_key"] == session_key
                    and all((session_key, ref) in _closed for ref in refs)):
                self._note("code_closed", row["id"], code=code, why="the question was closed")

    # ── deciding ────────────────────────────────────────────────────────────────────────────────

    async def tick(self, deaf: str, age: Optional[float] = 0.0) -> None:
        """``deaf`` and ``age``: see ``_intake``."""
        self._check_clock()
        self.serves = self.serves or bool(deaf) or age is not None
        if deaf:
            self.gap(deaf)
        elif self.listening_since is None:
            self.listening_since = self.clock()
        # What was read by now may still wait for its handler, behind this tick. By the next tick it has run.
        self._heard_until, self._read_until = self._read_until, self.clock() - (age or 0.0)
        await self._beat()
        inbox_read = self.inbox and await self._read_inbox()
        for q in list(self.questions.values()):
            if q.busy or q.ask_id and (not inbox_read or q.texted and self._inbox_calling):
                continue
            why, heard_until = await asyncio.to_thread(self._survey, q)
            if why:
                await self._drop(q, why)
            elif heard_until >= q.due and self._open(q):
                q.busy = True
                self._inbox_calling = self._inbox_calling or bool(q.ask_id and q.texted)
                self._spawn(self._reach(q, "call" if q.texted else "text"))

    def _open(self, q: _Question) -> bool:
        return self.questions.get(q.key) is q

    def _survey(self, q: _Question) -> tuple[str, float]:
        """``(why this question must be dropped or "", up to when every gateway has handled its events)``."""
        try:
            why = "off switch" if os.path.lexists(self.dir / "OFF") else self._hand_contact(q)
            beats = [self._gateway_beat(home, q) for home in (self.root, *sorted((self.root / "profiles").glob("*")))]
            if all(b is None for b in beats):  # the text store alone does not speak for the gateways
                why = why or "unknown: no gateway reports"
            texts, q.unread_lines = owner_reach_texts.survey(
                self.root, self.owner_ids.get(owner_reach_texts.PLATFORM, frozenset()), q.since, self.clock())
            beats.append(texts)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            logger.warning("owner reach: state not readable, question dropped", exc_info=True)
            return f"unknown: {type(exc).__name__}", 0.0
        reasons = [b for b in beats if isinstance(b, str)]
        why = why or next((b for b in reasons if not isinstance(b, _NotYet)), "")
        if reasons and not why:
            return reasons[0] if self.clock() >= q.hold_until else "", 0.0
        ats = [b for b in beats if isinstance(b, float)]
        return why, min(ats, default=0.0)

    def _gateway_beat(self, home: Path, q: _Question) -> float | str | None:
        """Up to when the gateway has handled its events, a reason to drop ``q`` (``_NotYet``: to wait), or None when it
        does not count: down all along, or without a platform that has an owner id."""
        from gateway.status import (
            live_gateway_pid_for_home, normalize_updated_at, read_runtime_status, runtime_status_pid_is_live)
        name = "default" if home == self.root else home.name
        own = name == self.profile
        path = home / "gateway_state.json"
        state = read_runtime_status(path)
        beat_path = self._beat_path(name)
        beat = json.loads(beat_path.read_text(encoding="utf-8-sig")) if beat_path.exists() else None
        event = beat and beat["owner"]
        if event and event["at"] >= q.since:  # also in an old beat: the process that wrote it may be gone
            return f"owner event: {event['platform']} {event['kind']} on {name}"
        serves = self.serves if own else beat is None or beat.get("serves", True)
        if (not own and state and (state.get("gateway_state") == "starting" or not serves)
                and runtime_status_pid_is_live(state) and (beat is None or beat["pid"] != state["pid"])):
            return _NotYet(f"unknown: {name} is still starting")  # its first beat tells whether it counts
        if not serves:
            return None
        if not own:
            if state is None:
                if path.exists():
                    return f"unknown: {name} has an unreadable state file"
                reported = beat and beat["at"] > q.heard_from - BEAT_STALE_S
                alive = reported or live_gateway_pid_for_home(home)
                return f"unknown: {name} runs without a state file" if alive else None
            if not runtime_status_pid_is_live(state):
                stamp = normalize_updated_at(state.get("updated_at"))
                down_before = stamp and datetime.fromisoformat(stamp).timestamp() < q.heard_from - BEAT_STALE_S
                return None if down_before else f"unknown: {name} stopped after the question"
        if beat is None or beat["pid"] != (state["pid"] if state and not own else os.getpid()) or abs(self.clock() - beat["at"]) > BEAT_STALE_S:
            return _NotYet(f"unknown: {name} does not report")
        if beat["listening_since"] is None or beat["listening_since"] > q.heard_from:
            return f"unknown: {name} was not listening the whole time ({beat['deaf']})"
        # After a stall the platform's next answer still brings what he sent meanwhile, also when the last read before
        # it had reached the due time.
        if beat["heard_until"] < q.due or self.clock() - beat["heard_until"] > BEAT_STALE_S:
            return _NotYet(f"unknown: {name} is behind with reading its input")
        return float(beat["heard_until"])

    def _hand_contact(self, q: _Question) -> str:
        """Somebody texted or called him by hand about this question since it was asked: never add to that."""
        contacts = [r for r in _rows(self.root / "state" / "ace-attention" / "ledger.jsonl") if r["ts"] >= q.since]
        ours = {row["send"] for row in _rows(self.ledger) if "send" in row}
        for row in contacts:
            if row.get("send_id") not in ours and self._names(row, q):
                return f"hand {row.get('kind')} since the question"
        return ""

    @staticmethod
    def _names(row: dict, q: _Question) -> bool:
        """This row of the door's ledger is about ``q``: it holds its ask id, its link or its words. A row with no
        question and no link (an old one) is about none."""
        said, link, limit = row.get("question") or "", row.get("link") or "", MAX_CHARS.get(row.get("kind"), MAX_CHARS["text"])
        if q.ask_id and re.search(rf"(?<![\w-]){re.escape(q.ask_id)}(?!\w)", said):  # "MS-A2" is not ask A2
            return True
        if link and q.link and (link == q.link or q.ask_id and link.startswith(f"{q.link}/")):  # an ask has its own forum post
            return True
        return bool(said) and _one_line(said, limit) == _one_line(q.text, limit)  # one of several in a message: not the others

    def _reserve(self, kind: str, q: _Question, text: str, send: str, asks: Sequence[_Question] = ()) -> str:
        """Write the send down first, under today's text cap across gateways. Returns why not, or ``""``."""
        from pm.filesystem import lock_fd
        fd = os.open(self.dir / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if not lock_fd(fd, wait=True, timeout=5):
                return "unknown: ledger lock busy"
            today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
            rows = _rows(self.ledger)
            events = [r["event"] for r in rows if r["local"].startswith(today)]
            if kind == "text" and events.count("would_text") - events.count("text_refused") >= TEXTS_A_DAY:
                return f"cap of {TEXTS_A_DAY} texts a day"
            unread = {"unread_lines": q.unread_lines} if kind == "text" and q.unread_lines else {}
            coded = {}
            if kind == "text" and not q.ask_id:  # a filed ask has an id of its own
                q.code = q.code or owner_reach_answers.next_code(rows)
                coded = {"code": q.code, "origin": q.origin, "link": q.link, "session_key": q.session_key,
                         "ask_refs": [ask.get("ref") for ask in q.asks]}
            self._append(f"would_{kind}", q.key, question=text, where=q.where, send=send,
                         asks=[ask.key for ask in asks], **unread, **coded)
            if coded:
                self.coded[q.key] = q
            return ""
        finally:
            os.close(fd)

    # ── asks filed in the approvals ledger ──────────────────────────────────────────────────────

    async def _read_inbox(self) -> bool:
        """Time each new blocking ask and drop each that is no longer open. False: not known which are open, so
        nothing is sent about any of them on this tick."""
        try:
            async with asyncio.timeout(INBOX_READ_CAP_S):
                rows = [line.split(maxsplit=2) for line in (await self._approve("list")).splitlines()]
                open_ids = {row[0] for row in rows if row[1:2] == ["open"]}
                listening = self.listening_since
                new = sorted(open_ids - self._inbox_seen)  # what ``list`` leaves out never changes
                if new and listening is not None:  # while deaf they wait for a later tick
                    ended, called = await asyncio.to_thread(self._ended)
                    for ask_id in new:
                        ask = json.loads(await self._approve("show", "--id", ask_id))
                        self._inbox_seen.add(ask_id)
                        if ask["blocking"] and f"inbox-{ask_id}" not in ended:
                            await self._time_ask(ask, listening, f"inbox-{ask_id}" in called)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):  # TimeoutError is an OSError
            if self._inbox_down_since is None:
                logger.warning("owner reach: the filed asks could not be read; none is sent until they can", exc_info=True)
                self._inbox_down_since = self.monotonic()
            return False
        if self._inbox_down_since is not None:
            logger.info("owner reach: the filed asks can be read again, %.0f s after the first failed read",
                        self.monotonic() - self._inbox_down_since)
            self._inbox_down_since = None
        for q in list(self.questions.values()):
            if q.ask_id and q.ask_id not in open_ids:
                await self._drop(q, "the ask is no longer open")
        return True

    def _ended(self) -> tuple[set[str], set[str]]:
        """The questions that no restart times again: texted (or maybe, when the process died in the send), or cancelled
        for a known reason. And those that a call read out, or maybe did."""
        ended, sends, calls = set(), [], {}
        for row in _rows(self.ledger):
            if row["event"] == "cancelled" and not row["why"].startswith("unknown"):
                ended.add(row["id"])
            elif row["event"] == "would_text":
                sends.append(row["id"])
            elif row["event"] == "text_refused" and row["id"] in sends:
                sends.remove(row["id"])
            elif row["event"] == "would_call":
                calls[row["id"]] = row.get("asks", ())  # a row from before this field names none
            elif row["event"] == "call_refused":
                calls.pop(row["id"], None)
        return ended.union(sends), set().union(*calls.values())

    async def _time_ask(self, ask: dict, listening: float, called: bool) -> None:
        since = float(ask["at"])
        heard_from = max(since, listening)
        key, link = f"inbox-{ask['id']}", (ask["surfaces"].get("forum") or {}).get("url") or ""
        # The session key is one of its own: ``close`` is for a chat's questions.
        q = _Question(key, ask["problem"], "the owner's inbox", link, since, heard_from + TEXT_AFTER_S,
                      session_key=key, ask_id=ask["id"], ask=ask, called=called, heard_from=heard_from)
        self.questions[key] = q
        await self._log("asked", key, where=q.where, link=link)

    async def _brief(self) -> str:
        """What a call reads out: every open blocking ask. Empty when none is open or the ledger did not answer."""
        try:
            async with asyncio.timeout(INBOX_READ_CAP_S):
                return (await self._approve("blocking-brief")).strip()
        except (OSError, RuntimeError):
            logger.warning("owner reach: the words of the call could not be read", exc_info=True)
            return ""

    async def _call_words(self, asks: list[_Question]) -> str:
        """The brief, if it fits and names none but ``asks``: the ledger also keeps open what he has cancelled by
        writing and what an earlier call read out. Otherwise each of ``asks`` in an equal share of the call."""
        brief = await self._brief()
        named = set(_NAMED_ASK.findall(brief))
        if not (brief and asks):  # none: he wrote just now
            return ""
        if len(brief) <= MAX_CHARS["call"] and named and named <= {q.ask_id for q in asks}:
            return brief
        share = MAX_CHARS["call"] // len(asks) - 1
        return " ".join(_one_line(f"{q.ask_id}: {q.text}", share) for q in asks)

    async def _approve(self, *args: str) -> str:
        from terminal_backends.local import hermes_subprocess_env
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(self._approve_script), *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=hermes_subprocess_env())
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=INBOX_READ_CAP_S)
        finally:
            if proc.returncode is None:
                proc.kill()  # not awaited: the cap is spent, and the loop reaps it
        if proc.returncode:
            raise RuntimeError(f"approve.py {args[0]}: exit {proc.returncode}")
        return out.decode("utf-8", "replace")

    @property
    def _approve_script(self) -> Path:
        return self.root / "scripts" / "approvals" / "approve.py"

    async def _called_about(self, asks: list[_Question]) -> None:
        """One call covers all it was worded for: those not texted yet still get their text, but no call of their own."""
        for q in asks:
            if q.texted:
                await self._drop(q, "covered by the call about another ask")
            else:
                q.called = True

    async def _wake_askers(self, asks: list[_Question], sid: str, out: str) -> None:
        """He answered call *sid*: wake the asking session of each of *asks* with his words. One that fails does not
        stop the next."""
        if not await asyncio.to_thread(call_wake_enabled, self.root):
            return
        said = await asyncio.to_thread(_call_words_masked, out, [q.ask.get("profile") for q in asks])
        for q in asks:
            try:
                await self._wake_agent(q.ask, sid, _call_wake_text(q.ask, sid, said))
            except Exception as exc:  # health: allow BLE001 -- see above; the traceback is logged
                logger.exception("owner reach: the session that asked %s was not woken with his answer on the call", q.ask_id)
                await self._log("call_wake_failed", q.key, sid=sid, why=type(exc).__name__)
            else:
                await self._log("call_wake", q.key, sid=sid)

    async def _wake_agent(self, ask: dict, sid: str, body: str) -> None:
        """Queue the wake as ``approve.py`` does for an answer it recorded: same wake name, one per ask and call."""
        from terminal_backends.local import hermes_subprocess_env
        title = f"{ask['id']}: the owner answered the phone call, read it"
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as fh:  # wake-agent copies it into its job
            fh.write(body)
            fh.flush()
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(self.root / "scripts" / "wake-agent"),
                "--origin", f"{ask['origin']['platform']}:{ask['origin']['chat_id']}", "--title", title, "--summary", title,
                "--body-file", fh.name, "--idempotency-key", f"owner-inbox-{ask['id']}-call-{sid}",
                "--wake-name", "owner-inbox", "--human-owner", "--home", str(self.root), "--transport", "socket",
                "--profile", ask.get("profile") or "default", stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=hermes_subprocess_env())
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=WAKE_CAP_S)
            finally:
                if proc.returncode is None:
                    proc.kill()
        if rc:
            raise RuntimeError(f"wake-agent: exit {rc}")

    # ── acting ──────────────────────────────────────────────────────────────────────────────────

    async def _reach(self, q: _Question, kind: str) -> None:
        about_asks = bool(q.ask_id) and kind == "call"
        asks: list[_Question] = []
        words, dialled = "", False
        try:
            if about_asks:
                asks = [other for other in list(self.questions.values()) if other.ask_id]
                words = await self._call_words(asks)
                if not words:
                    return  # the next tick reads the ledger again and decides
            send = uuid.uuid4().hex
            why = await asyncio.to_thread(self._reserve, kind, q, _worded(q, words, kind), send, asks)
            if why:
                await self._drop(q, why)
                return
            self._check_clock()
            why, heard_until = await asyncio.to_thread(self._survey, q)  # he may have written, or OFF appeared, meanwhile
            with self._close_lock:  # worded only now: some of its questions may have been closed meanwhile
                is_open, text = self._open(q), _worded(q, words, kind)
            if why or not is_open:
                await self._log(f"{kind}_refused", q.key, why="cancelled before the send")
                if kind == "text":
                    self.coded.pop(q.key, None)  # no text holds its code
                await self._drop(q, why)
                return
            if heard_until < q.due:
                await self._log(f"{kind}_refused", q.key, why="a gateway started or went quiet just before the send")
                return  # the next tick decides again
            dialled = True
            rc, out = await self._door(kind, q, text, send)
            by_approve = bool(q.ask_id) and kind == "text"
            result = next((line for line in reversed(out.splitlines())
                           if line.startswith("approve:" if by_approve else "RESULT:")), "")
            echo_busy = kind == "call" and rc == _ECHO_BUSY
            refused = echo_busy or rc in (_APPROVE_REFUSED if by_approve else _REFUSED)
            await asyncio.to_thread(  # not ``_log``: without this row the question goes no further
                self._append, f"{kind}_refused" if refused else f"{kind}ed", q.key, rc=rc, result=result)
            if echo_busy:
                await self._after_busy(asks or [q])
            elif kind == "call":
                self.questions.pop(q.key, None)
                if not refused:
                    await self._called_about(asks)
                if about_asks and rc == 0 and (answered := _ANSWERED.match(result)):
                    named = set(_NAMED_ASK.findall(text))
                    self._spawn(self._wake_askers([ask for ask in asks if ask.ask_id in named], answered[1], out))
            elif self._open(q):
                await self._after_text(q, rc, result)
        except Exception:
            logger.exception("owner reach: %s failed", kind)
            await self._drop(q, f"unknown: the {kind} failed")
            if dialled:  # his phone may have rung
                await self._called_about(asks)
        finally:
            if about_asks:
                self._inbox_calling = False
            q.busy = False

    async def _after_text(self, q: _Question, rc: int, result: str) -> None:
        # approve.py exits 0 only for a delivered text, or when this ask was texted before.
        if rc == 0 and (q.ask_id or result.startswith("RESULT: DELIVERED") and "received=true" in result):
            if q.called:
                await self._drop(q, "covered by the call about another ask")
            q.texted, q.due = True, self.clock() + CALL_AFTER_TEXT_S
            q.hold_until = q.due + HOLD_S
        elif rc == _NOT_NOW and not q.ask_id and self.clock() + RETRY_S <= q.hold_until:
            q.due = self.clock() + RETRY_S
        else:
            await self._drop(q, "the text was not proven delivered")

    async def _after_busy(self, asks: list[_Question]) -> None:
        """Nothing rang: each of *asks* that waited for this call is due again, or dropped once its hold is over."""
        retry = self.clock() + RETRY_S
        for q in asks:
            if not q.texted or q.due >= retry:
                continue
            if retry + 2 * TICK_S <= q.hold_until:  # the ticks it takes to know that he was silent up to ``retry``
                q.due = retry
            else:
                await self._drop(q, "Echo was busy until the hold ended")

    async def _door(self, kind: str, q: _Question, text: str, send: str) -> tuple[int, str]:
        from terminal_backends.local import build_subprocess_env
        script = self.root / "skills-shared/communication/get-ace-attention/scripts/get_attention.py"
        argv = [str(script), kind, "--question", text]
        argv += ["--where", q.where, "--link", q.link, "--code", q.code] if kind == "text" else []
        argv += [] if self.profile == "default" else ["--agent", self.profile.title()]
        if q.ask_id and kind == "text":
            argv = [str(self._approve_script), "text", "--id", q.ask_id]
        proc = await asyncio.create_subprocess_exec(
            sys.executable, *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            # The door copies the id into its ledger row, and refuses instead of queueing behind another sender.
            env=build_subprocess_env(scrub_secrets=False, inherit_profile_home=False, extra={"ATTENTION_SEND_ID": send}))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=DOOR_TIMEOUT_S[kind])
        except TimeoutError:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=10)
            raise
        return proc.returncode or 0, out.decode("utf-8", "replace")

    # ── records ─────────────────────────────────────────────────────────────────────────────────

    def _beat_path(self, name: str) -> Path:
        return self.dir / "gateways" / f"{name}.json"

    async def _beat(self) -> None:
        self._beats += 1
        beat = {"pid": os.getpid(), "n": self._beats, "at": self.clock(), "heard_until": self._heard_until,
                "listening_since": self.listening_since, "deaf": self.deaf, "owner": self.last_event,
                "serves": self.serves}
        try:
            await asyncio.to_thread(self._write_beat, beat)
        except OSError:  # raised out of ``tick``, it would restart the watcher, which forgets every question
            logger.exception("owner reach: beat not written; nothing is sent on an old one")

    def _write_beat(self, beat: dict) -> None:
        with self._beat_lock:
            if beat["n"] < self._beat_written:
                return  # a newer beat, which carries this one's event, is already on disk
            path = self._beat_path(self.profile)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json_write(path, beat, mode=0o600)
            self._beat_written = beat["n"]

    async def _record_event(self, cancelled: list[_Question], why: str) -> None:
        await self._beat()
        for q in cancelled:
            await self._log("cancelled", q.key, why=why)

    async def _drop(self, q: _Question, why: str) -> None:
        if self._open(q) and self.questions.pop(q.key, None):  # the agent thread may close it in between
            await self._log("cancelled", q.key, why=why, stage="call" if q.texted else "text")

    async def _log(self, event: str, key: str, **fields: Any) -> None:
        await asyncio.to_thread(self._note, event, key, **fields)

    def _note(self, event: str, key: str, **fields: Any) -> None:
        """A row that may be missing: raised, its failure could drop every open question of every chat."""
        try:
            self._append(event, key, **fields)
        except OSError:
            logger.exception("owner reach: the %s row of question %s is not in the ledger", event, key)

    def _append(self, event: str, key: str, **fields: Any) -> None:
        """Takes no lock and changes nothing that is there: it runs on the agent thread and between a text and its call."""
        now = self.clock()
        row = {"at": now, "local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "event": event,
               "id": key, "gateway": self.profile, **fields}
        # The line end in front: a row that another writer left unfinished must not take this one with it.
        data = ("\n" + json.dumps(row, ensure_ascii=False) + "\n").encode()
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.ledger, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            if os.write(fd, data) != len(data):  # a disk that fills up takes a part and reports no error
                raise OSError(f"owner reach: the {event} row was cut short")
        finally:
            os.close(fd)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("owner reach task failed", exc_info=task.exception())


# ── the gateway's side ──────────────────────────────────────────────────────────────────────────

_active: Optional[OwnerReach] = None
_unwatched: Optional[OwnerReach] = None  # what ``listen`` made, until ``watch`` takes it over
_failed: set[str] = set()


def _hook_failed(name: str) -> None:
    if name not in _failed:
        _failed.add(name)
        logger.exception("owner reach: %s failed (logged once); nothing is sent for questions open now", name)
    with contextlib.suppress(Exception):
        if _active is not None:
            _active.gap(f"{name} failed")


def _hook(fn: Callable) -> Callable:
    """Every function that an intake or turn path calls: a failure here is ours alone. It counts as a gap."""
    name = getattr(fn, "__qualname__", repr(fn))
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def guarded_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except Exception:  # health: allow BLE001 -- ours must never reach the caller; _hook_failed logs the traceback
                _hook_failed(name)
        return guarded_async

    @functools.wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:  # health: allow BLE001 -- ours must never reach the caller; _hook_failed logs the traceback
            _hook_failed(name)
    return guarded


def read_input(read: Callable, *args: Any) -> None:
    """Run an adapter's own reader of raw input as a hook."""
    _hook(read)(*args)


@_hook
def saw(adapter: Any, user_id: Any, kind: str, idle: float = 0.0) -> None:
    """A person did something on ``adapter``'s platform, ``idle`` seconds ago."""
    if _active is not None and _active.is_owner(adapter.platform.value, user_id):
        _active.saw(adapter.platform.value, kind, idle)


@_hook
def saw_somebody(platform: str, kind: str, idle: float = 0.0) -> None:
    """Input that carries no person to match (desktop, web, CLI, API server), so it may be him."""
    if _active is not None:
        _active.saw(platform, kind, idle)


@_hook
def saw_request(request: Any) -> None:
    """One frame from a desktop, web or CLI client, or from a worker, on the session socket."""
    if is_automatic(request):
        if request.get("method") == "client.activity":
            _saw_activity(request.get("params"))
        return
    saw_somebody("local", str((request.get("method") if isinstance(request, dict) else None) or "answer"))


def _saw_activity(params: Any) -> None:
    """The desktop app says how long ago he last touched the computer."""
    idle = params.get("idle_seconds") if isinstance(params, dict) else None
    if isinstance(idle, (int, float)) and idle >= 0 and params.get("away") is not True:
        saw_somebody("local", "at the computer", idle)


@_hook
def saw_http(method: str, path: str) -> None:
    """A request that a server has authorized. One that changes something may be his; it names nobody."""
    if method not in ("GET", "HEAD", "OPTIONS") and not is_automatic_path(path):
        saw_somebody("local", f"{method} {path}")


def reports_admitted(check: Callable) -> Callable:
    """For an adapter method that returns None when it lets a request in: such a request is reported. An object
    without a method and a path is no HTTP request: nothing is reported."""
    @functools.wraps(check)
    def checked(self: Any, request: Any) -> Any:
        refusal = check(self, request)
        if refusal is None and hasattr(request, "method") and hasattr(request, "path"):
            saw_http(request.method, request.path)
        return refusal
    return checked


def watch_listener(scope: Any, receive: Any) -> Any:
    return _watched(scope, receive) or receive


@_hook
def _watched(scope: Any, receive: Any) -> Any:
    """The gateway listener's other sockets: a key typed into a terminal, a click on a remote screen. Each socket
    checks the caller before it reads a first message, so what is read here was authorized."""
    if scope["type"] != "websocket" or scope["path"] in _QUIET_SOCKETS:
        return None
    path = direct_path(scope["path"])

    async def watched() -> Any:
        message = await receive()
        _saw_message(path, message)
        return message
    return watched


@_hook
def _saw_message(path: str, message: dict) -> None:
    if message.get("type") != "websocket.receive":
        return
    if path == "/api/ws":  # another gateway's session socket, relayed
        saw_request(json.loads(message.get("text") or message.get("bytes") or "null"))
    elif path not in _QUIET_SOCKETS and not is_automatic_message(path, message):
        saw_somebody("local", path)


@_hook
def gap(why: str) -> None:
    if _active is not None:
        _active.gap(why)


def owner_ids(platform: str) -> frozenset[str]:
    return _active.owner_ids.get(platform, frozenset()) if _active is not None else frozenset()


# (session key, ref) of each ``wait=false`` question its agent closed. Kept, not only applied to the questions
# open now: one can be closed while its message is still being sent.
_closed: set[tuple[str, str]] = set()


@_hook
def close(session_key: str, refs: list[str]) -> None:
    """``clarify(close=[...])``, a tap or a reply settled these questions of this chat: he is no longer reached about them."""
    if _active is not None:
        _closed.update((session_key, ref) for ref in refs)
        _active.close(session_key)
        _active.close_from_before(session_key)


def _summary(questions: list[dict]) -> str:
    more = f" (and {len(questions) - 1} more)" if len(questions) > 1 else ""
    return questions[0]["question"] + more


class Asked:
    """The blocking questions of one message, from the moment the agent asked them."""

    def __init__(self, questions: list[dict], session_key: str = "") -> None:
        self.questions: list[dict] = []
        self.session_key = session_key
        self.key, self.since = uuid.uuid4().hex, time.time()
        self.timed_out = False
        self._read(questions)

    @_hook
    def _read(self, questions: list[dict]) -> None:
        self.questions = [q for q in questions if q.get("blocking")]

    @staticmethod
    def _split(result: Any) -> bool:
        """The text went out as several messages, so no single one is known to hold every question."""
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        return bool(result.continuation_message_ids) or len(raw.get("message_ids") or ()) > 1

    @_hook
    async def posted(self, source: Any, result: Any, *, exact: bool = True, adapter: Any = None,
                     clarify_id: str = "") -> None:
        """The message is in the chat: start the timer. ``exact``: ``result`` names the message with the question."""
        if _active is None or not self.questions or not result.success:
            return
        await _active.arm(self.key, _summary(self.questions), source, since=self.since,
                          message_id=result.message_id if exact and not self._split(result) else None,
                          asks=self.questions, session_key=self.session_key, adapter=adapter, clarify_id=clarify_id)
        _active.close(self.session_key)  # what the agent closed while the message was being sent
        if not self.questions:  # closed meanwhile, on the agent thread
            self.closed()
        elif self.timed_out:  # likewise
            self.expired()

    @_hook
    def expired(self) -> None:
        """The wait timed out: he is still reached about it, and told that its buttons are dead."""
        self.timed_out = True
        if _active is not None and (question := _active.questions.get(self.key)):
            question.expired = True

    @_hook
    def closed(self) -> None:
        """The question is answered, cancelled or undelivered. One whose wait timed out is not closed: he has not seen
        it, so its text and call still come."""
        self.questions = []
        if _active is not None:
            _active.withdraw(self.key)


def configured_owner_ids() -> dict[str, frozenset[str]]:
    """``gateway.owner_reach.owner_ids``: platform -> one id or a list of ids."""
    from hermes_cli.config import read_host_root_config
    return ids_by_platform(((read_host_root_config().get("gateway") or {}).get("owner_reach") or {}).get("owner_ids"))


def ids_by_platform(ids: Any) -> dict[str, frozenset[str]]:
    return {str(p): frozenset(map(str, v if isinstance(v, list) else [v])) for p, v in (ids or {}).items() if v}


def inbox_reach_enabled() -> bool:
    """``gateway.owner_inbox.reach`` in the root config."""
    from hermes_cli.config import read_host_root_config
    from utils import is_truthy_value
    return is_truthy_value(((read_host_root_config().get("gateway") or {}).get("owner_inbox") or {}).get("reach"))


def call_wake_enabled(root: Path) -> bool:
    """``gateway.owner_inbox.call_wake`` in the root config, read at each answered call."""
    from hermes_cli.config import read_host_root_config
    from utils import is_truthy_value
    inbox = (read_host_root_config(root).get("gateway") or {}).get("owner_inbox") or {}
    return is_truthy_value(inbox.get("call_wake"), default=True)


def _call_words_masked(out: str, profiles: list) -> str:
    """The lines of his words in *out*, masked as this gateway's profile or any of the asking *profiles* masks them: all
    get the same words. As parts of one text, since a number read aloud may stop in one line and go on in the next."""
    from gateway.inbound_record import row_content
    from gateway.shutdown_flush import owner_named
    parts: Any = [{"type": "text", "text": line.removeprefix(_HE_SAID)} for line in out.splitlines() if line.startswith(_HE_SAID)]
    parts = row_content(parts)
    for name in dict.fromkeys(profiles):
        parts = row_content(parts, owner_named(name))
    return "\n".join(_HE_SAID + part["text"] for part in parts)


def _call_wake_text(ask: dict, sid: str, said: str) -> str:
    """What the asking session reads: first what to run, then his words, then the ask."""
    ask_id, options = ask["id"], ask.get("options") or []
    if ask["class"] == "decision":
        keys = "|".join(option["key"] for option in options)
        act = (f"Read his words below. If they answer {ask_id}, run:\napprove.py close --id {ask_id} --via call "
               f"--source-msg {sid} --reading <{keys}>")
    else:
        act = (f"{ask_id} is an approval, and an answer on a call never approves: approve.py close refuses it. Do not act "
               "on his words below; ask him to answer in writing.")
    return "\n\n".join([
        f"The owner answered the phone call that the gateway placed about {ask_id} (call sid {sid}). No agent has read his "
        f"answer yet, and nothing is recorded.",
        f"{act}\nThe call may have read out other asks too: if his words do not answer {ask_id}, leave it open. If it is "
        "closed already, there is nothing to do.",
        f"What he said, as transcribed on the call:\n{said}",
        "\n".join([f"The ask: {ask['problem']}", *(f"{option['key']}: {option['text']}" for option in options)])])


def _intake(runner: Any, ids: dict[str, frozenset[str]], secondaries: Sequence[dict] = ()) -> tuple[str, Optional[float]]:
    """``(why this gateway may be missing something the owner does or "", seconds since all its input was read)``.
    Only platforms with an owner id count; without one the seconds are None. *secondaries* are the platform states of
    the other profiles it serves; ``watch`` reads them first, because that opens files."""
    primary = runner._primary_profile_name or "default"
    for name in runner._served_profile_homes or {}:
        if name != primary and (name not in runner._profile_configs or runner._profile_configs[name].yaml_unreadable
                                or name in (runner._unreadable_signatures or {})):
            return f"the config of profile {name} did not load", 0.0
    for name, state in (item for s in (runner._primary_platform_states(), *secondaries) for item in s.items()):
        if name in ids and state in ("retrying", "unavailable"):
            return f"{name} is {state}", 0.0
    oldest = None
    for adapters in (runner.adapters, *runner._profile_adapters.values()):
        for platform, adapter in adapters.items():
            if platform.value not in ids:
                continue
            age = adapter.intake_age
            if age is None:
                return f"{platform.value} intake not certain", 0.0
            oldest = max(oldest or 0.0, age)
    return "", oldest


async def _create() -> Optional[OwnerReach]:
    global _active
    from hermes_constants import get_default_hermes_root, get_process_hermes_home
    ids = await asyncio.to_thread(configured_owner_ids)
    if not ids:
        return None
    _active = OwnerReach(get_default_hermes_root(), get_process_hermes_home(), ids,
                         inbox=await asyncio.to_thread(inbox_reach_enabled))
    return _active


@_hook
async def listen() -> None:
    """Before the first adapter connects: what he does while the gateway still starts must cancel too. Nothing is timed
    or sent before ``watch`` runs."""
    global _unwatched
    _unwatched = await _create()


async def watch(runner: Any) -> None:
    """Supervised gateway task. A respawn starts empty, like a restart."""
    global _unwatched
    reach, _unwatched = _unwatched, None
    reach = reach or await _create()
    if reach is None:
        return
    logger.info("owner reach: on (off switch: %s)", reach.dir / "OFF")
    while runner._running:
        names = runner._profile_adapters.keys() | runner._profile_failed_platforms.keys()
        secondaries = await runner._secondary_states_off_loop(names, reach.owner_ids.keys()) if names else ()
        await reach.tick(*_intake(runner, reach.owner_ids, secondaries))
        await asyncio.sleep(TICK_S)
